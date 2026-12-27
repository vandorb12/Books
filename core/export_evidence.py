"""M7-004 export evidence inventory: the exact attachment selection an export
preview shows, checked against the protected bytes it stands for.

Controlling contracts: ``M7_004_TICKET.md`` (preview the exact evidence
selection; preselect business evidence; separate opt-in personal-register
export), ``M7_ROADMAP.md`` §Resolve before the affected slice starts — the
accepted M7-004 evidence default ("preselect in-scope issued invoice PDFs,
clearly business-only receipts and statements for confirmed business-only
accounts. Show the owner the exact selection before download and let them
deselect attachments. List withheld, missing and changed evidence separately.
Full mixed-use statements belong only in the separate opt-in personal-register
export. Preserve the associated business postings and privacy-safe evidence
links in the business archive") — and ``M6_M7_HANDOFF.md`` §§1–3, 5–6 (the
storage keys and identities this reads, and the fact that the coverage read
model reports ``source_files_reverified: false`` so "the M7 archive must
separately check file availability and hashes").

What this module owns
---------------------
``attachment_inventory`` builds one ordered, JSON-serializable list of every
source-evidence candidate the export package could carry, each with:

* its stable identity (``attachment_id``, the source record kind/id, the
  account it belongs to) so the manifest and the CSVs can cite the same thing;
* the recorded file identity (``recorded_sha256``, ``recorded_bytes``,
  ``original_filename``) copied from the immutable row that preserves it;
* the *observed* file identity, read fresh through the accepted protected
  readers: ``available`` (present and hash-matching), ``missing`` (the row
  exists, the bytes do not), ``changed`` (bytes present, hash differs),
  ``unsafe_path`` (the recorded location leaves protected storage or is not a
  plain file), ``oversized`` (beyond the export byte cap);
* whether it is preselected for this package, whether the owner's reviewed
  decisions keep it, and the reason it is withheld, missing or changed.

Only ``available`` evidence can enter a package. Everything else is *declared*
— never silently dropped (``V1_PORTABILITY.md`` acceptance 6: "A missing source
file appears explicitly rather than vanishing silently").

Privacy boundary (``V1_PORTABILITY.md`` rule 6, accepted M7-004 default)
-----------------------------------------------------------------------
A business-owned account is a confirmed business-only account: its statements
and imports are preselected in the business package. A personal register is
mixed-use or personal-only: its full statements belong only in the opt-in
personal package, so they are withheld from the business package with a stated
reason while the business postings they support and their privacy-safe links
stay in the business archive. A reviewed capture with no business part is
personal-only evidence; an unreviewed capture is not "clearly business-only"
either, so its receipt is withheld from the default business selection until
the owner reviews it (rule 6). A receipt that carries a personal split — a
mixed purchase — documents the whole purchase including its personal part, so
it is not clearly business-only either: the confirmed posting and its exact
split stay, the receipt does not. A wholly business expense (its reviewed split
is all business, with no personal part) is clearly business-only evidence even
when a personal card funded it: its receipt is preselected and carried in the
business archive, while the full personal-card statement that also records the
purchase stays withheld. Funding a purchase on a personal register is what makes
that register's *statement* personal detail; it does not by itself make a
*receipt* personal detail — the purchase's own reviewed purpose does. Whatever
the business package withholds on privacy grounds is what the opt-in personal
package carries, so a withholding is a boundary rather than a deletion.

A withheld candidate is still listed, with a privacy-safe reference: its file
name, archive member name, storage location and purchase facts are stripped and
the stripping is disclosed in ``filename_withheld_reason``. So is its private
file fingerprint and byte count (``recorded_sha256``, ``observed_sha256``,
``recorded_bytes``, ``observed_bytes``) and the personal specifics inside
``integrity_detail`` (the resolved storage path, the hashes, the size): a hash
lets a reader fingerprint the withheld personal file and a byte count narrows
what it could be, so they are personal detail even when the bytes themselves are
withheld. What stays on a withheld candidate is the *availability* finding
(``integrity_status``) and the omission reason — enough to explain the omission
without fingerprinting the file. The bytes are still bound to the approval, but
through a keyed aggregate digest (``_privacy_safe_integrity_digest``), never a
per-file fingerprint the business book publishes.

Boundary: this inventory reads. It writes nothing, changes nothing, and builds
no archive (that is ``core.export_archive``). It is not a coverage judgment:
``core.report_coverage`` judges coverage; this module checks files.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path

from django.conf import settings

from . import report_scope
from . import statement_imports
from . import statement_reconciliation_evidence as statement_evidence
from .models import (
    ExpenseCapture,
    ExpenseReview,
    Invoice,
    OWNERSHIP_BUSINESS,
    PurchaseAllocation,
    ReimbursablePurchase,
    StatementImport,
    StatementReconciliationEvidence,
)

EXPORT_EVIDENCE_VERSION = "m7-004-evidence-1"

#: The two packages the export offers. They are separate ZIPs, never one ZIP
#: with personal data mixed in (V1_PORTABILITY rule 6).
PACKAGE_BUSINESS = "business"
PACKAGE_PERSONAL = "personal"
EXPORT_PACKAGES = (PACKAGE_BUSINESS, PACKAGE_PERSONAL)

KIND_STATEMENT_PDF = "statement-pdf"
KIND_STATEMENT_CSV = "statement-csv"
KIND_INVOICE_PDF = "invoice-pdf"
KIND_EXPENSE_RECEIPT = "expense-receipt"
KIND_PURCHASE_RECEIPT = "purchase-receipt"
ATTACHMENT_KINDS = (KIND_STATEMENT_PDF, KIND_STATEMENT_CSV, KIND_INVOICE_PDF,
                    KIND_EXPENSE_RECEIPT, KIND_PURCHASE_RECEIPT)

#: What the observed bytes say about one recorded source file.
STATUS_AVAILABLE = "available"
STATUS_MISSING = "missing"
STATUS_CHANGED = "changed"
STATUS_UNSAFE_PATH = "unsafe_path"
STATUS_OVERSIZED = "oversized"
ATTACHMENT_STATUSES = (STATUS_AVAILABLE, STATUS_MISSING, STATUS_CHANGED,
                       STATUS_UNSAFE_PATH, STATUS_OVERSIZED)

#: Why an attachment is not in this package, or why it is declared instead of
#: carried. Each one is shown in the preview and repeated in the manifest.
REASON_MIXED_USE_STATEMENT = "mixed_or_personal_statement_business_package"
REASON_PERSONAL_ONLY_EVIDENCE = "withheld_personal_only_evidence"
REASON_UNREVIEWED_CAPTURE = "withheld_capture_not_yet_reviewed"
REASON_RECEIPT_NOT_BUSINESS_ONLY = "withheld_receipt_not_clearly_business_only"
REASON_OUTSIDE_PACKAGE = "not_part_of_this_package"
REASON_OWNER_DESELECTED = "owner_deselected"
REASON_FILE_MISSING = "declared_missing_source_file"
REASON_FILE_CHANGED = "declared_changed_source_file"
REASON_PATH_UNSAFE = "declared_unsafe_source_location"
REASON_OVERSIZED = "declared_oversized_source_file"

#: Statement evidence and statement imports are the only records whose bytes
#: live under a dedicated protected directory with a flat key; invoice PDFs and
#: receipts record an absolute path under ``DATA_DIR``. Both are checked.
MAX_ATTACHMENT_BYTES = int(getattr(settings, "EXPORT_MAX_ATTACHMENT_BYTES",
                                   20 * 1024 * 1024))

STATUS_LABELS = {
    STATUS_AVAILABLE: "available and matching its recorded hash",
    STATUS_MISSING: "missing from protected storage",
    STATUS_CHANGED: "present but its bytes no longer match the recorded hash",
    STATUS_UNSAFE_PATH: "recorded location is outside protected storage",
    STATUS_OVERSIZED: "larger than the export byte cap",
}

REASON_LABELS = {
    REASON_MIXED_USE_STATEMENT: (
        "A full statement of a personal (mixed-use or personal-only) register "
        "would disclose personal activity. It belongs only in the separate "
        "opt-in personal-register export; the business postings it supports "
        "and their privacy-safe links stay in the business archive."),
    REASON_PERSONAL_ONLY_EVIDENCE: (
        "This evidence stands for a purchase the owner reviewed as wholly "
        "personal: no business posting exists, so it is personal-only "
        "evidence and stays out of the default business package."),
    REASON_UNREVIEWED_CAPTURE: (
        "This capture has no reviewed business purpose yet, so its receipt is "
        "not clearly business-only evidence. It stays in Needs Review and out "
        "of the default business selection until the owner confirms it."),
    REASON_RECEIPT_NOT_BUSINESS_ONLY: (
        "This receipt stands for a purchase that is not clearly business-only: "
        "it carries a personal split. The receipt documents the whole purchase, "
        "including its personal part, so it is withheld from the default "
        "business package. The confirmed business posting, its exact split and "
        "its owner-funding side stay in the business archive, and the receipt "
        "travels only in the opt-in personal-register export. A wholly business "
        "expense with no personal split is clearly business-only even when a "
        "personal card funded it, so its receipt is not withheld."),
    REASON_OUTSIDE_PACKAGE: (
        "This evidence belongs to the other package: business evidence is "
        "preselected in the business export, personal registers in the "
        "opt-in personal-register export."),
    REASON_OWNER_DESELECTED: (
        "The owner deselected this attachment on the reviewed preview."),
    REASON_FILE_MISSING: (
        "The preserved row exists but its file does not: the omission is "
        "declared in the preview and the manifest instead of vanishing."),
    REASON_FILE_CHANGED: (
        "The stored bytes no longer match the hash the record pinned: the file "
        "is omitted and declared as changed, and the books are exported as "
        "they stand."),
    REASON_PATH_UNSAFE: (
        "The recorded location leaves protected document storage or is not a "
        "plain file inside it, so the file is not read; the omission is "
        "declared."),
    REASON_OVERSIZED: (
        "The file is larger than the export byte cap, so it is not carried; "
        "the omission is declared with its recorded size."),
}

#: The withholding reasons that mark a business-package candidate as *personal
#: evidence* whose file identity and private fingerprint must not travel in the
#: business book. These are chosen by the evidence's own nature — a personal
#: register's statement, a purchase the owner reviewed as wholly personal, a
#: purchase carrying a personal split — and hold on a business or a personal
#: funding register alike: funding is not what makes them personal detail, the
#: reviewed purpose and the register's own activity are. ``REASON_UNREVIEWED_
#: CAPTURE`` is deliberately absent: an unreviewed capture is personal detail
#: only while it sits on a personal register (its own withheld document), not a
#: business register's receipt awaiting review.
PRIVACY_WITHHELD_REASONS = (
    REASON_MIXED_USE_STATEMENT,
    REASON_PERSONAL_ONLY_EVIDENCE,
    REASON_RECEIPT_NOT_BUSINESS_ONLY,
)

#: Domain label for the keyed export-integrity salt, so the aggregate digest is
#: bound to this purpose and not reusable as a general-purpose MAC.
_PERSONAL_INTEGRITY_DOMAIN = b"m7-004-personal-evidence-integrity"


class ExportEvidenceError(Exception):
    """Base for every export-evidence refusal."""


class ExportEvidenceInputError(ExportEvidenceError):
    """The export request is not a request built by
    ``core.report_scope.build_report_request``, the package name is not one of
    the two contracted packages, or an owner decision names an attachment that
    does not exist in this selection. Nothing is guessed at."""


def attachment_inventory(export_request: dict, *, package: str,
                         decisions=None, using: str = "default",
                         integrity_sink=None) -> list[dict]:
    """The exact attachment selection one export package would carry.

    ``export_request`` is the same shared M7-001 request every report and
    download uses, so the archive's scope can never disagree with the reports
    the owner signed off on. ``package`` chooses the business or the personal
    register export. ``decisions`` is the owner's reviewed include/exclude
    choice, ``{attachment_id: True|False}``; a decision naming an attachment
    that is not in this selection is refused rather than ignored.

    ``integrity_sink`` is an optional mapping the caller supplies to receive the
    keyed aggregate of every withheld personal file's integrity facts under the
    ``personal_evidence_digest`` key. The business preview and ZIP never publish
    a withheld personal file's own hash or byte count, yet the approval must
    still be invalidated if those bytes change after the preview; the sink hands
    that private aggregate to ``core.export_archive`` so it can fold the binding
    into the selection digest without exposing a per-file fingerprint.

    The returned list is ordered by ``attachment_id`` and every row is
    JSON-serializable: it is what the preview shows, what the selection digest
    hashes, and what the manifest records.
    """
    _require_request(export_request)
    if package not in EXPORT_PACKAGES:
        raise ExportEvidenceInputError(
            f"export package {package!r} is not contracted: the export offers "
            f"{PACKAGE_BUSINESS} and {PACKAGE_PERSONAL} packages, never a "
            "third kind.")
    decisions = _require_decisions(decisions)

    rows = _candidates(export_request, package, using=using)
    for row in rows:
        _apply_status(row)
    rows.sort(key=lambda row: row["attachment_id"])

    # The default business package never carries the file identity or private
    # fingerprint of personal evidence: a withheld personal statement's or
    # receipt's name, archive member name, storage location, hash and byte count
    # would disclose or fingerprint personal activity even when the bytes
    # themselves are withheld (V1_PORTABILITY rule 6, accepted M7-004 evidence
    # default). The test is the evidence's own nature, not the funding account: a
    # personal register's statement, a wholly personal purchase and a purchase
    # carrying a personal split are personal evidence on a business or a personal
    # register alike, while a clearly business-only receipt — including one a
    # personal card funded — keeps its identity so the archive can carry its
    # bytes. Each withheld candidate stays listed with a privacy-safe reference
    # and its availability finding so the preview can explain the withholding; the
    # opt-in personal package keeps the full identity and fingerprint.
    if package == PACKAGE_BUSINESS:
        personal_integrity: list = []
        for row in rows:
            if _is_personal_detail_candidate(row):
                personal_integrity.append(_integrity_facts(row))
                _withhold_personal_file_identity(row)
        if integrity_sink is not None:
            integrity_sink["personal_evidence_digest"] = (
                _privacy_safe_integrity_digest(personal_integrity))

    unknown = set(decisions) - {row["attachment_id"] for row in rows}
    if unknown:
        raise ExportEvidenceInputError(
            f"attachment decisions name selections that do not exist in this "
            f"export: {sorted(unknown)}. Preview the export again; a decision "
            "may only change an attachment the preview actually listed.")
    for row in rows:
        if row["attachment_id"] in decisions:
            requested = decisions[row["attachment_id"]]
            if requested and not row["include"]:
                # A decision may only turn an attachment off. Turning one on
                # would override either the privacy line or the integrity
                # finding the preview just disclosed, and neither is a checkbox
                # choice: the personal statement belongs in the personal
                # package, and a missing or changed file cannot be carried.
                reason = row["reason_text"] or (
                    "it is not a preselected, available attachment of this "
                    "package")
                raise ExportEvidenceInputError(
                    f"attachment {row['attachment_id']} cannot be included in "
                    f"this package: {reason}. The export preview shows what can "
                    "be removed, not what can be forced in.")
            if not requested and row["withheld_reason"] is None:
                row["withheld_reason"] = REASON_OWNER_DESELECTED
            row["include"] = requested
        row["reason_text"] = _reason_text(row)
        row["status_label"] = STATUS_LABELS.get(row["integrity_status"],
                                                "not checked")
        # Only a file this package can actually carry is offered as a choice:
        # a preselected, hash-matching attachment may be turned off. A withheld,
        # missing or changed file is reported, never offered as a checkbox.
        row["can_deselect"] = bool(row["preselected"]
                                   and row["integrity_status"] == STATUS_AVAILABLE)
    return rows


# --- candidate gathering ------------------------------------------------------


def _candidates(export_request: dict, package: str, *, using: str) -> list[dict]:
    scope = export_request["accounts"]
    window_start, window_end = _window(export_request)
    rows: list[dict] = []

    if package == PACKAGE_BUSINESS:
        # Business-only accounts are preselected; personal registers stay
        # visible as withheld candidates so the preview can explain the
        # withholding rather than hide that the file exists.
        for account in scope["business"]:
            rows.extend(_statement_candidates(account, "business", package,
                                              using=using))
        for account in scope["personal_funding"] + scope["personal_excluded"]:
            group = ("personal_funding"
                     if account in scope["personal_funding"] else "personal_excluded")
            rows.extend(_statement_candidates(account, group, package,
                                              using=using))
        rows.extend(_invoice_candidates(window_start, window_end, using=using))
        rows.extend(_receipt_candidates(window_start, window_end, using=using))
    else:
        # The opt-in personal package carries the personal registers only:
        # business evidence already belongs to the business archive. A personal
        # register's own purchase receipts belong here too: they are the evidence
        # the business package withholds, so the owner can still export them.
        for account in scope["personal_funding"] + scope["personal_excluded"]:
            group = ("personal_funding"
                     if account in scope["personal_funding"] else "personal_excluded")
            rows.extend(_statement_candidates(account, group, package,
                                              using=using))
        rows.extend(_receipt_candidates(window_start, window_end, using=using,
                                        personal_registers=True))
    return rows


def _statement_candidates(account: dict, group: str, package: str,
                          *, using: str) -> list[dict]:
    """Statement evidence and statement imports of one tracked account.

    A business-owned account is a confirmed business-only account, so its
    statements are business evidence and are preselected in the business
    package. A personal register's full statement is mixed-use or
    personal-only evidence: it is preselected only in the opt-in personal
    package and withheld from the business package with its reason shown, so
    the owner sees the withholding instead of discovering it later.
    """
    business_only = group == "business"
    preselect = (business_only and package == PACKAGE_BUSINESS) or (
        not business_only and package == PACKAGE_PERSONAL)
    rows: list[dict] = []

    evidence = (StatementReconciliationEvidence.objects.using(using)
                .filter(account_id=account["id"])
                .order_by("id"))
    for record in evidence:
        row = _base_row(
            attachment_id=f"{KIND_STATEMENT_PDF}-{record.pk}",
            kind=KIND_STATEMENT_PDF,
            source_kind="statement_reconciliation_evidence",
            source_id=record.pk,
            source_label=(f"statement evidence {record.evidence_id} "
                          f"({record.original_filename})"),
            account=account, group=group,
            original_filename=record.original_filename,
            recorded_sha256=record.file_sha256,
            recorded_bytes=record.byte_length,
            locator=record.storage_key,
            locator_kind="protected-directory",
        )
        row["evidence_id"] = str(record.evidence_id)
        row["reviewed_periods"] = sorted(
            f"{review.reconciliation.period_start.isoformat()}.."
            f"{review.reconciliation.period_end.isoformat()}"
            for review in record.reconciliation_reviews.select_related(
                "reconciliation").all())
        row["preselected"] = preselect
        row["include"] = preselect
        if not preselect:
            row["withheld_reason"] = (
                REASON_MIXED_USE_STATEMENT if package == PACKAGE_BUSINESS
                else REASON_OUTSIDE_PACKAGE)
        rows.append(row)

    imports = (StatementImport.objects.using(using)
               .filter(profile__account_id=account["id"])
               .select_related("profile")
               .order_by("id"))
    for record in imports:
        row = _base_row(
            attachment_id=f"{KIND_STATEMENT_CSV}-{record.pk}",
            kind=KIND_STATEMENT_CSV,
            source_kind="statement_import",
            source_id=record.pk,
            source_label=(f"statement import {record.request_id} "
                          f"({record.original_filename})"),
            account=account, group=group,
            original_filename=record.original_filename,
            recorded_sha256=record.file_sha256,
            recorded_bytes=record.byte_length,
            locator=record.storage_key,
            locator_kind="protected-directory",
        )
        row["request_id"] = str(record.request_id)
        row["mapping_hash"] = record.profile.mapping_hash
        row["row_count"] = record.rows.count()
        row["preselected"] = preselect
        row["include"] = preselect
        if not preselect:
            row["withheld_reason"] = (
                REASON_MIXED_USE_STATEMENT if package == PACKAGE_BUSINESS
                else REASON_OUTSIDE_PACKAGE)
        rows.append(row)
    return rows


def _invoice_candidates(window_start, window_end, *, using: str) -> list[dict]:
    """Preserved PDF versions of invoices issued inside the export window.

    Every preserved version is a candidate, not only the current one: rule 5
    keeps issued PDFs, and a correction chain is only auditable when each
    issued version is available. Invoices outside the window are not export
    candidates; their records still appear as operational rows with their own
    dates.
    """
    rows: list[dict] = []
    invoices = (Invoice.objects.using(using)
                .filter(issue_date__gte=window_start, issue_date__lte=window_end)
                .select_related("client")
                .order_by("id"))
    for invoice in invoices:
        pdfs = invoice.pdf_versions.select_related("invoice").order_by("version")
        for pdf in pdfs:
            row = _base_row(
                attachment_id=f"{KIND_INVOICE_PDF}-{pdf.pk}",
                kind=KIND_INVOICE_PDF,
                source_kind="invoice_pdf",
                source_id=pdf.pk,
                source_label=(f"invoice {invoice.number or invoice.pk} "
                              f"v{pdf.version}"),
                account=None, group="business",
                original_filename=f"{invoice.number or invoice.pk}_v{pdf.version}.pdf",
                recorded_sha256=pdf.sha256_hex,
                recorded_bytes=pdf.byte_length,
                locator=pdf.storage_path,
                locator_kind="data-dir-path",
            )
            row["invoice_id"] = invoice.pk
            row["invoice_number"] = invoice.number
            row["invoice_status"] = invoice.status
            row["issue_date"] = _iso(invoice.issue_date)
            row["version"] = pdf.version
            row["is_current_version"] = bool(pdf.is_current)
            row["submitted_version"] = (invoice.submitted_pdf_version == pdf.version)
            row["preselected"] = True
            row["include"] = True
            rows.append(row)
    return rows


def _receipt_candidates(window_start, window_end, *, using: str,
                        personal_registers: bool = False) -> list[dict]:
    """Receipts of reviewed captures with a business part, and of dated
    reimbursable purchases inside the window.

    A capture the owner reviewed as wholly personal is personal-only evidence:
    withheld from the business package with its reason shown. An unreviewed
    capture is not clearly business-only either, so its receipt stays out of
    the default business selection while the capture itself appears in the
    unresolved-items file (rule 6). A receipt that carries a personal split — a
    mixed purchase — documents the personal side of the purchase as much as its
    business side, so it is not clearly business-only either. A wholly business
    expense (its reviewed split is all business) is clearly business-only even
    when a personal card funded it, so its receipt is preselected: the funding
    source does not make a receipt personal detail, the purchase's own reviewed
    purpose does.

    ``personal_registers`` selects the other package: the receipts the business
    package withholds are exactly the ones the opt-in personal-register export
    carries, so the owner can still export the evidence of their own purchases.
    A wholly business receipt the business package carries is not repeated here,
    and a reimbursable client purchase receipt is business evidence in either
    package.
    """
    rows: list[dict] = []
    captures = (ExpenseCapture.objects.using(using)
                .filter(capture_date__gte=window_start, capture_date__lte=window_end)
                .select_related("funding_account", "linked_purchase")
                .order_by("id"))
    for capture in captures:
        review = (ExpenseReview.objects.using(using)
                  .filter(capture_id=capture.pk).first())
        # The personal side of a purchase is what its *reviewed purpose* carries:
        # a capture the owner reviewed as wholly personal, or one that carries a
        # personal split. Funding is not a personal side — a wholly business
        # expense a personal card paid for is still wholly business, and its
        # receipt is clearly business-only evidence (M7_ROADMAP.md §Resolve,
        # accepted M7-004 evidence default).
        personal_side = review is not None and (
            review.business_cents == 0 or review.personal_cents > 0)
        if personal_registers:
            if not personal_side:
                # A purchase with no personal split and no personal decision is
                # not this package's subject: a wholly business receipt, on any
                # register, belongs to the business archive, and an unreviewed
                # purchase belongs to neither package — the business package
                # declares its withholding and the unresolved-items file names it
                # until the owner decides.
                continue
            # The opt-in personal package is where this evidence belongs: the
            # owner asked for their own registers, so a receipt the business
            # package withheld on privacy grounds is carried here rather than
            # left out of both packages.
            preselected, withheld = True, None
        elif review is None:
            preselected, withheld = False, REASON_UNREVIEWED_CAPTURE
        elif review.business_cents == 0:
            preselected, withheld = False, REASON_PERSONAL_ONLY_EVIDENCE
        elif review.personal_cents > 0:
            # A receipt that carries a personal split documents the whole
            # purchase including its personal part. It is not "clearly
            # business-only" evidence, so it stays out of the default business
            # selection: the confirmed business posting and its exact split stay,
            # the receipt does not. A personal funding account, on its own, does
            # not put a wholly business receipt in this branch.
            preselected, withheld = False, REASON_RECEIPT_NOT_BUSINESS_ONLY
        else:
            # A reviewed capture whose split is all business is clearly
            # business-only evidence, on a business or a personal funding
            # register alike, so its receipt is preselected in the business
            # archive.
            preselected, withheld = True, None
        for receipt in capture.receipts.filter(is_current=True).order_by("id"):
            row = _base_row(
                attachment_id=f"{KIND_EXPENSE_RECEIPT}-{receipt.pk}",
                kind=KIND_EXPENSE_RECEIPT,
                source_kind="expense_receipt_file",
                source_id=receipt.pk,
                source_label=(f"expense capture {capture.pk} receipt "
                              f"({receipt.filename})"),
                account=_account_ref(capture.funding_account),
                group=("business" if capture.funding_account_id is not None
                       and capture.funding_account.ownership == OWNERSHIP_BUSINESS
                       else "personal_funding"
                       if capture.funding_account_id is not None else "unassigned"),
                original_filename=receipt.filename,
                recorded_sha256=receipt.sha256_hex,
                recorded_bytes=receipt.byte_length,
                locator=receipt.storage_path,
                locator_kind="data-dir-path",
            )
            row["capture_id"] = capture.pk
            row["capture_date"] = _iso(capture.capture_date)
            row["capture_vendor"] = capture.vendor or capture.description
            row["review_status"] = capture.review_status
            row["business_cents"] = review.business_cents if review else None
            row["personal_cents"] = review.personal_cents if review else None
            row["preselected"] = preselected
            row["include"] = preselected
            row["withheld_reason"] = withheld
            rows.append(row)

    purchases = (ReimbursablePurchase.objects.using(using)
                 .filter(purchase_date__gte=window_start,
                         purchase_date__lte=window_end)
                 .select_related("client").order_by("id"))
    for purchase in purchases:
        for receipt in purchase.receipts.filter(is_current=True).order_by("id"):
            row = _base_row(
                attachment_id=f"{KIND_PURCHASE_RECEIPT}-{receipt.pk}",
                kind=KIND_PURCHASE_RECEIPT,
                source_kind="receipt_document",
                source_id=receipt.pk,
                source_label=(f"purchase {purchase.pk} receipt "
                              f"({receipt.filename})"),
                account=None, group="business",
                original_filename=receipt.filename,
                recorded_sha256=receipt.sha256_hex,
                recorded_bytes=receipt.byte_length,
                locator=receipt.storage_path,
                locator_kind="data-dir-path",
            )
            row["purchase_id"] = purchase.pk
            row["purchase_date"] = _iso(purchase.purchase_date)
            row["purchase_vendor"] = purchase.vendor or purchase.description
            row["allocated_to_invoice_id"] = (
                PurchaseAllocation.objects.using(using)
                .filter(purchase_id=purchase.pk, is_active=True)
                .values_list("invoice_id", flat=True).first())
            row["preselected"] = True
            row["include"] = True
            rows.append(row)
    return rows


# --- integrity: the observed bytes behind one recorded identity ---------------


def _apply_status(row: dict) -> None:
    """Check the recorded file against protected storage and record what was
    found. The check never trusts the recorded hash: it re-reads the bytes."""
    observed = read_attachment_bytes(row)
    row["observed_sha256"] = observed["sha256"]
    row["observed_bytes"] = observed["byte_length"]
    row["integrity_detail"] = observed["detail"]
    if observed["status"] == STATUS_AVAILABLE and observed["sha256"] != row["recorded_sha256"]:
        # The bytes are readable but they are not the bytes the record pinned.
        observed = {"status": STATUS_CHANGED, "sha256": observed["sha256"],
                    "byte_length": observed["byte_length"],
                    "detail": (f"stored bytes hash to {observed['sha256']} "
                               f"while the record pins {row['recorded_sha256']}")}
    row["integrity_status"] = observed["status"]
    if observed["status"] == STATUS_AVAILABLE:
        row["archive_path"] = _archive_path(row)
        return
    row["archive_path"] = None
    row["include"] = False
    # ``preselected`` stays what the package policy says (this evidence would be
    # included by default); the integrity finding is carried beside it, so a
    # reader can tell "not wanted here" from "wanted here but unreadable". A
    # privacy withholding keeps its own reason: the file's readability is a
    # separate fact already recorded in integrity_status and integrity_detail.
    if row["withheld_reason"] is None:
        row["withheld_reason"] = {
            STATUS_MISSING: REASON_FILE_MISSING,
            STATUS_CHANGED: REASON_FILE_CHANGED,
            STATUS_UNSAFE_PATH: REASON_PATH_UNSAFE,
            STATUS_OVERSIZED: REASON_OVERSIZED,
        }[observed["status"]]


def read_attachment_bytes(row: dict, *, content: bool = False) -> dict:
    """Read one recorded source file through its accepted protected reader.

    Returns ``{status, sha256, byte_length, detail}`` (and ``content`` when the
    caller asked for the bytes). A file whose recorded location escapes
    protected storage is refused before it is opened, and the refusal is
    reported as a declared omission rather than raised to the owner as a crash.
    This is the file reverification the M6 coverage read model explicitly does
    not do (``M6_M7_HANDOFF.md`` §3, §6).
    """
    kind = row["kind"]
    if kind in (KIND_STATEMENT_PDF, KIND_STATEMENT_CSV):
        return _read_protected_directory_file(kind, row["source_id"], content)
    return _read_data_dir_path(row["locator"], content)


def _read_protected_directory_file(kind: str, source_id, content: bool = False) -> dict:
    """Statement evidence and statement imports: flat keys inside their own
    protected directory, opened through the accepted M6 readers so the same
    containment rules apply here as on the app's own download routes. The row
    is re-read from the database, so a stale in-memory copy can never point the
    export at a file the stored record no longer names."""
    try:
        if kind == KIND_STATEMENT_PDF:
            record = StatementReconciliationEvidence.objects.filter(
                pk=source_id).first()
            if record is None:
                raise statement_evidence.StatementEvidenceError(
                    f"statement evidence {source_id} no longer exists")
            handle = statement_evidence.open_original(record)
        else:
            record = StatementImport.objects.filter(pk=source_id).first()
            if record is None:
                raise statement_imports.StatementStorageError(
                    f"statement import {source_id} no longer exists")
            handle = statement_imports.open_original(record)
    except Exception as exc:  # the accepted readers' own refusals
        text = str(exc)
        status = (STATUS_MISSING if "missing from protected storage" in text
                  else STATUS_UNSAFE_PATH)
        return {"status": status, "sha256": None, "byte_length": None,
                "detail": text}
    try:
        return _digest_handle(handle, content)
    finally:
        try:
            handle.close()
        except Exception:
            pass


def _read_data_dir_path(storage_path, content: bool = False) -> dict:
    """Invoice PDFs and receipts store an absolute path under ``DATA_DIR``.

    The path is only honoured when it resolves to a plain regular file inside
    ``DATA_DIR``: a symlink, a directory, a path that escapes the data root, or
    a location on another volume is refused as unsafe. Nothing outside the
    protected data root is ever read into an export package.
    """
    def refusal(status: str, detail: str, size=None) -> dict:
        return {"status": status, "sha256": None, "byte_length": size,
                "content": None, "detail": detail}

    if not isinstance(storage_path, str) or not storage_path.strip():
        return refusal(STATUS_UNSAFE_PATH, "the recorded storage path is empty")
    data_root = os.path.realpath(str(settings.DATA_DIR))
    raw = os.path.abspath(str(storage_path))
    if os.path.islink(raw):
        return refusal(STATUS_UNSAFE_PATH,
                       f"the recorded path {raw!r} is a symlink; export reads "
                       "plain files only")
    resolved = os.path.realpath(raw)
    if not _inside(resolved, data_root):
        return refusal(STATUS_UNSAFE_PATH,
                       f"the recorded path resolves outside protected document "
                       f"storage ({data_root})")
    if not os.path.isfile(resolved):
        return refusal(STATUS_MISSING,
                       f"the recorded file is missing from protected document "
                       f"storage ({resolved})")
    try:
        size = os.path.getsize(resolved)
    except OSError as exc:
        return refusal(STATUS_UNSAFE_PATH,
                       f"the recorded file could not be inspected: {exc}")
    if size > MAX_ATTACHMENT_BYTES:
        return refusal(STATUS_OVERSIZED,
                       f"the file is {size} bytes, over the export cap of "
                       f"{MAX_ATTACHMENT_BYTES} bytes", size=size)
    try:
        payload = Path(resolved).read_bytes()
    except OSError as exc:
        return refusal(STATUS_UNSAFE_PATH,
                       f"the recorded file could not be read: {exc}")
    return {"status": STATUS_AVAILABLE,
            "sha256": hashlib.sha256(payload).hexdigest(),
            "byte_length": len(payload),
            "content": payload if content else None, "detail": ""}


def _digest_handle(handle, content: bool = False) -> dict:
    digest = hashlib.sha256()
    chunks: list = []
    total = 0
    while True:
        chunk = handle.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_ATTACHMENT_BYTES:
            return {"status": STATUS_OVERSIZED, "sha256": None,
                    "byte_length": total, "content": None,
                    "detail": f"the file is larger than the export cap of "
                              f"{MAX_ATTACHMENT_BYTES} bytes"}
        digest.update(chunk)
        if content:
            chunks.append(chunk)
    return {"status": STATUS_AVAILABLE, "sha256": digest.hexdigest(),
            "byte_length": total, "content": b"".join(chunks) if content else None,
            "detail": ""}


def _inside(path: str, root: str) -> bool:
    path, root = os.path.normcase(path), os.path.normcase(root)
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


# --- row shape ----------------------------------------------------------------


def _base_row(*, attachment_id: str, kind: str, source_kind: str, source_id,
              source_label: str, account, group, original_filename,
              recorded_sha256, recorded_bytes, locator, locator_kind) -> dict:
    return {
        "attachment_id": attachment_id,
        "kind": kind,
        "source_kind": source_kind,
        "source_id": source_id,
        "source_label": source_label,
        "account_id": account["id"] if account else None,
        "account_name": account["name"] if account else None,
        "account_ownership": account["ownership"] if account else None,
        "scope_group": group,
        "original_filename": original_filename,
        "recorded_sha256": recorded_sha256,
        "recorded_bytes": recorded_bytes,
        "observed_sha256": None,
        "observed_bytes": None,
        "integrity_status": None,
        "integrity_detail": "",
        "preselected": False,
        "include": False,
        "withheld_reason": None,
        "reason_text": "",
        "archive_path": None,
        "locator": locator,
        "locator_kind": locator_kind,
        "filename_withheld_reason": None,
    }


def _withhold_personal_file_identity(row: dict) -> None:
    """Strip a personal-evidence candidate's private file identity and fingerprint
    from a *withheld* business-package candidate.

    The candidate stays in the selection so the preview can explain the
    withholding, but its file name, its archive member name, its storage location,
    its recorded and observed hash, its recorded and observed byte count, and the
    purchase facts of a personally funded capture that this package withholds are
    personal-register facts and never travel in the business book. A candidate this
    package preselects is never passed here: a clearly business-only receipt — even
    one a personal card funded — keeps its identity and fingerprint so its bytes can
    be carried. What stays in a withheld candidate is the privacy-safe reference a
    declaration needs — attachment id, kind, source record, account, the
    availability finding (``integrity_status``) and the disclosed reason — and
    nothing that would fingerprint the withheld file. The withheld bytes are still
    bound to the approval, through the keyed aggregate digest built in
    ``attachment_inventory``, not through a per-file fingerprint published here."""
    row["source_label"] = _privacy_safe_label(row)
    row["original_filename"] = None
    row["archive_path"] = None
    row["locator"] = None
    row["filename_withheld_reason"] = (
        "the file name of a personal register's own document is personal detail "
        "(V1_PORTABILITY rule 6)")
    # The private file fingerprint and byte count are personal detail too: a hash
    # lets a reader fingerprint the withheld personal file and a byte count narrows
    # what it could be, even though its bytes are not carried. The keyed aggregate
    # digest keeps the approval bound to those bytes without publishing them.
    row["recorded_sha256"] = None
    row["observed_sha256"] = None
    row["recorded_bytes"] = None
    row["observed_bytes"] = None
    # Availability (integrity_status) and the omission reason stay; only the detail
    # that would name the resolved storage path, the hashes or the size is dropped.
    row["integrity_detail"] = ""
    # A personally funded purchase's vendor, date and personal split describe the
    # purchase, not the confirmed business posting. The business book carries the
    # posting and its business side; the purchase's own facts travel only in the
    # opt-in personal package.
    for key in ("capture_vendor", "capture_date", "personal_cents"):
        if key in row:
            row[key] = None
    if row["scope_group"] == "personal_excluded":
        # A personal-only register contributes no coverage metadata at all.
        row["reviewed_periods"] = None


def _is_personal_detail_candidate(row: dict) -> bool:
    """Whether this business-package candidate is personal evidence whose file
    identity and private fingerprint must be withheld from the business book.

    The test is the evidence's own nature, not the funding account. A personal
    register's statement, a wholly personal purchase and a purchase carrying a
    personal split are personal evidence on a business or a personal register
    alike. A wholly business purchase (preselected, carried) is never personal
    detail on either funding source, and an owner's own deselection of a business
    attachment is a choice, never a privacy withholding. An unreviewed capture is
    personal detail only while it sits on a personal register — a business
    register's unreviewed receipt is a business document awaiting review."""
    if row["preselected"]:
        return False
    reason = row["withheld_reason"]
    if reason in PRIVACY_WITHHELD_REASONS:
        return True
    if reason == REASON_UNREVIEWED_CAPTURE and row["account_ownership"] == "personal":
        return True
    return False


def _integrity_facts(row: dict) -> dict:
    """The full integrity facts of one candidate, captured *before* any privacy
    redaction, for the keyed aggregate the approval is bound to."""
    return {
        "attachment_id": row["attachment_id"],
        "integrity_status": row["integrity_status"],
        "recorded_sha256": row["recorded_sha256"],
        "observed_sha256": row["observed_sha256"],
        "recorded_bytes": row["recorded_bytes"],
        "observed_bytes": row["observed_bytes"],
    }


def _export_integrity_salt() -> bytes:
    """A secret salt derived from the app's signing key, never written to any
    archive member. It keys the withheld-evidence aggregate so a recipient who
    holds the archive cannot recompute or verify a candidate fingerprint."""
    secret = str(getattr(settings, "SECRET_KEY", "") or "").strip()
    if not secret:
        secret = "m7-004-unset-export-integrity-salt"
    return hmac.new(_PERSONAL_INTEGRITY_DOMAIN, secret.encode("utf-8"),
                    hashlib.sha256).digest()


def _privacy_safe_integrity_digest(facts: list) -> str:
    """A keyed aggregate of every withheld personal file's integrity facts.

    The business preview and ZIP never carry a withheld personal document's own
    hash or byte count; this keyed digest lets the export still prove, through the
    selection digest, that those withheld bytes did not change after the preview.
    It is keyed with a secret derived from the signing key, so it reveals no
    per-file value and cannot be brute-forced into a fingerprint, and it changes
    whenever any withheld file's availability or bytes change."""
    payload = json.dumps(facts, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False).encode("utf-8")
    return hmac.new(_export_integrity_salt(), payload, hashlib.sha256).hexdigest()


def _privacy_safe_label(row: dict) -> str:
    """Drop the trailing ``(filename)`` a candidate's label carries, keeping the
    identity part (source kind and stable id) that a privacy-safe link needs."""
    label = str(row.get("source_label") or "")
    if label.endswith(")") and " (" in label:
        label = label.rsplit(" (", 1)[0]
    return label


def _archive_path(row: dict) -> str:
    """The flat, safe member name the file will be written under.

    The member name is built from the stable ``attachment_id`` and a sanitized
    basename: no directory traversal, no drive letter, no leading slash, and
    the recorded storage key is never reused as an archive path."""
    name = str(row["original_filename"] or "").replace("\\", "/").split("/")[-1]
    name = "".join(char for char in name if ord(char) >= 32 and ord(char) != 127)
    name = name.strip().replace("..", "_")
    if not name or name in (".", ".."):
        name = row["attachment_id"]
    return f"source-evidence/{row['attachment_id']}--{name}"


def _reason_text(row: dict) -> str:
    parts = []
    if row["integrity_status"] and row["integrity_status"] != STATUS_AVAILABLE:
        parts.append(f"{STATUS_LABELS[row['integrity_status']]}"
                     + (f": {row['integrity_detail']}" if row["integrity_detail"]
                        else ""))
    if row["withheld_reason"]:
        parts.append(REASON_LABELS[row["withheld_reason"]])
    return " ".join(parts)


def _account_ref(account) -> dict | None:
    if account is None:
        return None
    return {"id": account.pk, "name": account.name, "type": account.account_type,
            "ownership": account.ownership, "currency": account.currency,
            "is_active": account.is_active}


def _window(export_request: dict):
    from datetime import date
    return (date.fromisoformat(export_request["economic_window"]["start"]),
            date.fromisoformat(export_request["economic_window"]["end"]))


def _require_request(export_request):
    if not isinstance(export_request, dict) or (
            export_request.get("version") != report_scope.REPORT_SCOPE_VERSION):
        raise ExportEvidenceInputError(
            "the export consumes a request built by "
            "core.report_scope.build_report_request, the same scope every "
            "report and download uses; a hand-assembled dict is not an export "
            "request.")


def _require_decisions(decisions) -> dict:
    if decisions is None:
        return {}
    if not isinstance(decisions, dict):
        raise ExportEvidenceInputError(
            "attachment decisions are a mapping of attachment id to include "
            "flag, exactly as the preview's checkboxes submit them.")
    for key, value in decisions.items():
        if not isinstance(key, str) or not key:
            raise ExportEvidenceInputError(
                f"attachment decision key {key!r} is not an attachment id.")
        if not isinstance(value, bool):
            raise ExportEvidenceInputError(
                f"attachment decision for {key!r} must be include (true) or "
                "exclude (false); an unset choice is not a third option.")
    return dict(decisions)


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None
