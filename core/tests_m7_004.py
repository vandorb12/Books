"""M7-004: the portable business archive, its evidence preview, and its approvals.

Controlling contracts: ``M7_004_TICKET.md`` (a versioned UTF-8 CSV ZIP and
manifest carrying stable IDs, complete journal splits, opening/prior-period
representation, operational records, lineage and coverage; preview the exact
attachment selection before download; preselect business evidence; a change
after approval requires fresh approval; a separate opt-in personal-register
export), ``V1_PORTABILITY.md`` (the six minimum package contents, the export
guardrails, acceptance 3 "re-run export without data changes: economic records
and totals are identical", acceptance 6 "a missing source file appears
explicitly rather than vanishing silently", and rule 6's privacy line), and
``M7_ROADMAP.md`` §Resolve before the affected slice starts (the accepted
M7-004 evidence default and the accepted privacy line for mixed-use
statements).

The fixture is the shared M7 synthetic book every M7 slice reads — four
registers with verified 2026-03-31 anchors, April and May reconciled through
the accepted M6 confirmation, the walkthrough re-split, the tax reserve, the
submitted unpaid invoice and the unbilled week — extended with the facts an
export has to handle: a business receipt, a wholly personal capture with its
own receipt, an unreviewed capture, a resolved business register row, an
unresolved personal register row, and (in the integrity tests) a source file
that is missing, changed, or recorded outside protected storage.

Covered here:
* **archive-to-report parity**: the exported ``journal_lines.csv`` rebuilt by
  hand reproduces ``trial_balance.csv``'s opening and period bands,
  ``ending = opening + movement`` for every account, and the control totals of
  ``core.report_ledger.ledger_trial_balance`` — the archive is the same posted
  journal the accepted M7-002 reports read, never a second source of truth;
* **exact splits and lineage stay**: every exported entry balances, a corrected
  event reads as its whole reversal/replacement chain, the personally funded
  business expense keeps its business posting and its 3000 Owner Contribution
  side, and balance-only opening/bridge chains are named apart;
* **privacy across every file**: the business package carries no personal
  register balances, no personal-only capture or its audited no-post decision,
  no personal statement bytes, no row-level personal register data, and names
  every exclusion in ``evidence_manifest.csv`` and the manifest; the business
  part of a mixed purchase and the coverage dates/reasons the M7-001 rule
  requires do stay; each privacy-review finding is then asserted as a named sentinel value: a personal register's own document
   name, a personal-only register row, the wholly personal purchase's vendor,
   purpose and receipt name, a personal register's reconciliation wording,
   statement balance and saved coverage ranges, the purchase total and personal
   side of a personally funded expense, a personal institution and card digits —
   each proven to be a real book fact, then proven absent from every decoded ZIP
   member, every member name, the manifest, the README and the preview, with the
   privacy-safe identity, coverage date or integrity hash that replaced it and the
   reason column that discloses each withholding;
* **authenticated, bound approval**: the download is refused for a token that
  is not the owner's own preview of this package, for a selection the owner
  changed, for a source file that changed after the preview, for a book fact
  that changed after the preview, and for a disclosed missing/changed file the
  owner did not acknowledge; a forced inclusion of withheld evidence is refused
  at the service boundary;
* **path and byte safety**: archive member names are plain relative paths, a
  recorded location that escapes protected storage is refused and *declared*,
  and two builds over unchanged books with the same approval are byte-identical;
* **read-only**: a preview and a download create no model row, no posting, no
  review, no reconciliation or coverage change, and write no file.

Boundary: no GnuCash/QuickBooks adapter (M7-005), no standalone file
conversion, no institution-compatibility claim (the M6 private-profile gate is
still deferred), and no tax-ready claim.
"""

from __future__ import annotations

import csv
import datetime
import hashlib
import io
import json
import os
import re
import zipfile
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.test import SimpleTestCase

from core import export_archive as archive
from core import export_evidence as evidence
from core import statement_imports
from core import statement_reconciliation_evidence as evidence_store
from core.expense_review import confirm_expense_review, prepare_expense_review
from core.expenses import capture_expense, new_capture_token, upload_capture_receipt
from core.models import (
    EXPENSE_CLASS_PERSONAL,
    ExpenseReview,
    InvoicePDF,
    StatementImport,
)
from core.report_ledger import ledger_trial_balance
from core.statement_match_candidates import KIND_CLIENT_PAYMENT

from .tests_m6_reconciliation_confirmation import _stored_files
from .tests_m7_001 import (
    APRIL_START,
    MAY_END,
    MAY_START,
    PDF,
    RECEIPT_DATE,
)
from .tests_m7_002 import (
    OPENING_BANK,
    OPENING_PERSONAL_BANK,
    bank_code,
)
from .tests_m7_003 import SignedBookTestBase

CARD_RECEIPT_BYTES = b"%PDF-1.4 synthetic card receipt\n%%EOF\n"
PERSONAL_RECEIPT_BYTES = b"%PDF-1.4 synthetic personal-only receipt\n%%EOF\n"
UNREVIEWED_RECEIPT_BYTES = b"%PDF-1.4 synthetic unreviewed receipt\n%%EOF\n"
PERSONAL_ONLY_DATE = datetime.date(2026, 5, 6)
PERSONAL_ONLY_CENTS = 3000
UNREVIEWED_DATE = datetime.date(2026, 5, 20)
UNREVIEWED_CENTS = 1800
PERSONAL_ROW_DATE = datetime.date(2026, 5, 21)
PERSONAL_ROW_CENTS = 22000
PERSONAL_ROW_TEXT = "Personal deposit detail the business archive must not carry"
FUNDING_ROW_DATE = datetime.date(2026, 5, 22)
FUNDING_ROW_CENTS = 4500
FUNDING_ROW_TEXT = "Mixed-use register row still awaiting its owner decision"
PERSONAL_ONLY_VENDOR = "Synthetic personal-only supplier"
PERSONAL_ONLY_PURPOSE = "Owner's own purchase, recorded for completeness"
PERSONAL_RECEIPT_NAME = "personal-only-receipt.pdf"
PERSONAL_INSTITUTION = "Synthetic Personal Savings Bank"
PERSONAL_LAST4 = "0417"
INVOICE_ISSUE_DATE = datetime.date(2026, 4, 25)
APRIL_MAY_QUERY = f"start={APRIL_START.isoformat()}&end={MAY_END.isoformat()}"
# A wholly business expense (its reviewed split is all business) that a personal
# card paid for: the accepted M7-004 evidence default preselects its clearly
# business-only receipt in the business archive while the full personal-card
# statement that also records the purchase stays withheld (M7_ROADMAP.md
# §Resolve, acceptance example).
BUSINESS_ON_PERSONAL_DATE = datetime.date(2026, 5, 10)
BUSINESS_ON_PERSONAL_CENTS = 6000
BUSINESS_ON_PERSONAL_RECEIPT_NAME = "synthetic-business-on-personal-card-receipt.pdf"
BUSINESS_ON_PERSONAL_RECEIPT_BYTES = (
    b"%PDF-1.4 synthetic business receipt paid on a personal card\n%%EOF\n")
# A mixed purchase (business split + personal split) on the same personal card:
# its receipt documents the personal part too, so it stays withheld from the
# business archive and travels only in the opt-in personal package.
MIXED_ON_PERSONAL_DATE = datetime.date(2026, 5, 12)
MIXED_ON_PERSONAL_CENTS = 10000
MIXED_ON_PERSONAL_PERSONAL_CENTS = 4000
MIXED_ON_PERSONAL_RECEIPT_NAME = "synthetic-mixed-on-personal-card-receipt.pdf"
MIXED_ON_PERSONAL_RECEIPT_BYTES = (
    b"%PDF-1.4 synthetic mixed purchase receipt on a personal card\n%%EOF\n")
# Distinctive receipts for the fingerprint-redaction tests. Each carries unique
# bytes, so its SHA-256 and its byte count are values that appear nowhere else in
# the package: a scan can prove a withheld personal file's fingerprint and size do
# not leak into any preview field or ZIP member, on a business or a personal
# funding register alike.
FP_PERSONAL_ONLY_DATE = datetime.date(2026, 5, 8)
FP_PERSONAL_ONLY_NAME = "fp-personal-only-receipt.pdf"
FP_PERSONAL_ONLY_BYTES = (
    b"%PDF-1.4 distinctive wholly-personal receipt fingerprint probe\n%%EOF\n")
FP_MIXED_PERSONAL_DATE = datetime.date(2026, 5, 9)
FP_MIXED_PERSONAL_NAME = "fp-mixed-personal-receipt.pdf"
FP_MIXED_PERSONAL_BYTES = (
    b"%PDF-1.4 distinctive mixed purchase receipt on a personal card probe\n%%EOF\n")
FP_MIXED_BUSINESS_DATE = datetime.date(2026, 5, 11)
FP_MIXED_BUSINESS_NAME = "fp-mixed-business-receipt.pdf"
FP_MIXED_BUSINESS_BYTES = (
    b"%PDF-1.4 distinctive mixed purchase receipt on a business card probe\n%%EOF\n")
FP_BUSINESS_PERSONAL_DATE = datetime.date(2026, 5, 13)
FP_BUSINESS_PERSONAL_NAME = "fp-business-on-personal-receipt.pdf"
FP_BUSINESS_PERSONAL_BYTES = (
    b"%PDF-1.4 distinctive wholly-business receipt paid on a personal card probe\n%%EOF\n")


# ---------------------------------------------------------------------------
# The export fixture: the shared M7 book plus the facts an export must handle.
# ---------------------------------------------------------------------------


class ExportBookTestBase(SignedBookTestBase):
    """The signed M7-003 book plus receipts, a wholly personal capture, an
    unreviewed capture, one resolved business register row and one unresolved
    personal register row."""

    # This short-lived override must not overlap a test-lifetime patch.
    provides_issue_clock = True

    def setUp(self):
        # The shared book uses early April. For this export the
        # invoice must belong to the exported window, so the fixture pins the
        # issuance civil date inside the window (finalize stamps issue_date
        # from this one seam; nothing else in the book reads it). The same seam
        # stamps finalized_at and submission_date, and the export's derived
        # receivable columns are the dated reading as of the window's last day:
        # an invoice finalized after that day was not a receivable then. Pinning
        # the issue date alone would leave the record self-contradictory (issued
        # 25 April, finalized in December), so the finalize clock is pinned to
        # the same instant. Nothing else in the book is restaged.
        issued = datetime.datetime(2026, 4, 25, 12, 0, tzinfo=datetime.timezone.utc)
        with mock.patch("core.finalize._issue_local_date",
                        return_value=INVOICE_ISSUE_DATE), \
             mock.patch("core.finalize._utc_now", return_value=issued):
            super().setUp()
        self.card_receipt = upload_capture_receipt(
            self.card_charge, CARD_RECEIPT_BYTES, "synthetic-card-receipt.pdf",
            "application/pdf")
        self.personal_only_capture = self.personal_only_charge(
            self.personal_card, PERSONAL_ONLY_CENTS, on=PERSONAL_ONLY_DATE)
        self.personal_only_receipt = upload_capture_receipt(
            self.personal_only_capture, PERSONAL_RECEIPT_BYTES,
            PERSONAL_RECEIPT_NAME, "application/pdf")
        self.unreviewed_capture, _created = capture_expense(
            new_capture_token(), UNREVIEWED_DATE, UNREVIEWED_CENTS,
            vendor="Synthetic unreviewed supplier",
            business_purpose="Customer part, not yet reviewed",
            funding_account=self.bank)
        self.unreviewed_receipt = upload_capture_receipt(
            self.unreviewed_capture, UNREVIEWED_RECEIPT_BYTES,
            "unreviewed-receipt.pdf", "application/pdf")
        self.resolved_row = self.movement(
            self.bank, 25000, on=RECEIPT_DATE,
            description="Synthetic client deposit row")
        self.resolve_against_receipt(self.resolved_row, self.payment)
        self.personal_row = self.movement(
            self.personal_bank, PERSONAL_ROW_CENTS, on=PERSONAL_ROW_DATE,
            description=PERSONAL_ROW_TEXT)
        self.funding_row = self.movement(
            self.personal_card, FUNDING_ROW_CENTS, on=FUNDING_ROW_DATE,
            description=FUNDING_ROW_TEXT)
        # The shared M6 matching fixtures stage register rows without storing the
        # import's original bytes. An export test needs honest integrity, so this
        # fixture writes the pinned bytes into protected statement storage where
        # the accepted reader (core.statement_imports.open_original) opens them.
        # A missing or changed file is then something a test creates on purpose,
        # never an artifact of the fixture.
        directory = os.path.join(str(settings.DATA_DIR),
                                 statement_imports.STORAGE_DIR_NAME)
        os.makedirs(directory, exist_ok=True)
        for record in StatementImport.objects.all():
            with open(os.path.join(directory, record.storage_key), "wb") as stream:
                stream.write(b"date,description,amount\n")

    # --- fixture builders ------------------------------------------------------
    def personal_only_charge(self, account, amount_cents, *, on):
        capture, _created = capture_expense(
            new_capture_token(), on, amount_cents,
            vendor=PERSONAL_ONLY_VENDOR,
            business_purpose=PERSONAL_ONLY_PURPOSE,
            funding_account=account)
        facts = {
            "classification": EXPENSE_CLASS_PERSONAL,
            "funding_account_id": account.pk, "expense_ledger_id": None,
            "business_cents": 0, "personal_cents": amount_cents,
        }
        plan = prepare_expense_review(capture.pk, **facts)
        confirm_expense_review(capture.pk, **facts, actor="synthetic owner",
                               expected_digest=plan.digest)
        return capture

    def resolve_against_receipt(self, movement, payment):
        candidate = self.candidate_for(movement, payment.pk,
                                       source_kind=KIND_CLIENT_PAYMENT)
        self.confirm(movement, candidate,
                     reason="This register row is the client payment I recorded.")
        return movement

    # --- export helpers ---------------------------------------------------------
    def export_request(self):
        """One canonical request per test, reused by every preview and build.

        ``build_report_request`` stamps its own generation instant, and the
        selection digest covers that instant: the view flow pins the preview's
        instant into the approval token, and these service-level tests stand
        in for that pinning by reusing the very same request the preview used.
        """
        if not hasattr(self, "_export_request"):
            self._export_request = self.april_may()
        return self._export_request

    def preview(self, package=evidence.PACKAGE_BUSINESS, *, decisions=None,
                request=None):
        return archive.build_export_preview(
            request or self.export_request(), package=package,
            decisions=decisions)

    def approval(self, preview):
        return {
            "selection_digest": preview["selection_digest"],
            "approved_by": "synthetic owner",
            "approved_at": datetime.datetime(
                2026, 6, 1, 12, 0, tzinfo=datetime.timezone.utc).isoformat(),
            "token_id": "synthetic-approval",
            "omissions_acknowledged": True,
        }

    def download(self, package=evidence.PACKAGE_BUSINESS, *, decisions=None,
                 request=None, approval=None):
        preview = self.preview(package, decisions=decisions, request=request)
        return archive.build_export_archive(
            request or self.export_request(), package=package,
            decisions=decisions, approval=approval or self.approval(preview))

    @staticmethod
    def members(built) -> dict:
        with zipfile.ZipFile(io.BytesIO(built["bytes"])) as archive_file:
            return {name: archive_file.read(name)
                    for name in archive_file.namelist()}

    @staticmethod
    def rows(payload) -> list:
        return list(csv.DictReader(io.StringIO(payload.decode("utf-8"), newline="")))

    @staticmethod
    def cents(value) -> int:
        return int(value or 0)

    def evidence_rows(self, members) -> list:
        return self.rows(members["evidence_manifest.csv"])

    def included_paths(self, members) -> set:
        return {row["archive_path"] for row in self.evidence_rows(members)
                if row["included"] == "true"}

    def source_members(self, members) -> set:
        return {name for name in members if name.startswith("source-evidence/")}

    def personal_document_names(self) -> list:
        """The file names the personal registers' own documents carry, plus the
        receipt of the purchase the owner reviewed as wholly personal. A privacy
        claim about a personal file is only as good as these names: they are what
        a real statement or receipt file looks like."""
        return [self.pdfs[self.personal_card.pk].original_filename,
                self.pdfs[self.personal_bank.pk].original_filename,
                PERSONAL_RECEIPT_NAME]

    def all_business_text(self, members) -> str:
        """Every record file's text at once: a privacy claim is about the whole
        package, not about the one file a reviewer happens to look at."""
        return "\n".join(payload.decode("utf-8", "replace")
                         for name, payload in members.items()
                         if name.endswith(".csv") or name.endswith(".md")
                         or name == "manifest.json")


# ---------------------------------------------------------------------------
# Archive-to-report parity: the CSV journal reproduces the accepted trial balance.
# ---------------------------------------------------------------------------


class ArchiveLedgerParityTests(ExportBookTestBase):
    def test_the_exported_journal_lines_rebuild_the_trial_balance(self):
        built = self.download()
        members = self.members(built)
        lines = self.rows(members["journal_lines.csv"])
        trial = {row["code"]: row for row in self.rows(members["trial_balance.csv"])}

        rebuilt: dict = {}
        for line in lines:
            cell = rebuilt.setdefault(line["code"], {"opening": [0, 0], "period": [0, 0]})
            band = "period" if line["band"] == "period" else "opening"
            index = 0 if line["direction"] == "debit" else 1
            cell[band][index] += self.cents(line["amount_cents"])

        self.assertEqual({code: [cell["opening"], cell["period"]]
                          for code, cell in rebuilt.items()}, {
            code: [
                [self.cents(row["opening_debit_cents"]),
                 self.cents(row["opening_credit_cents"])],
                [self.cents(row["period_debit_cents"]),
                 self.cents(row["period_credit_cents"])],
            ] for code, row in trial.items()})
        # ending = opening + movement, in each account's own normal direction.
        for code, row in trial.items():
            self.assertEqual(
                self.cents(row["ending_balance_cents"]),
                self.cents(row["opening_balance_cents"])
                + self.cents(row["movement_balance_cents"]), code)

    def test_the_control_totals_match_the_accepted_trial_balance_report(self):
        built = self.download()
        members = self.members(built)
        report = ledger_trial_balance(self.export_request())
        totals = {row["band"]: row for row in self.rows(members["trial_balance_totals.csv"])}
        for band in ("opening", "period", "ending"):
            expected = report[f"{band}_totals"]
            self.assertEqual(self.cents(totals[band]["debit_cents"]),
                             expected["debit_cents"], band)
            self.assertEqual(self.cents(totals[band]["credit_cents"]),
                             expected["credit_cents"], band)
            self.assertEqual(totals[band]["balanced"], "true", band)
        self.assertEqual(built["manifest"]["trial_balance_totals"]["opening"],
                         report["opening_totals"])
        # The archive's own ledger summary agrees with the report's counts.
        self.assertEqual(built["manifest"]["ledger"]["period_line_count"],
                         report["period_line_count"])
        self.assertEqual(built["manifest"]["ledger"]["carried_line_count"],
                         report["carried_line_count"])
        self.assertEqual(built["manifest"]["ledger"]["balance_only_entry_ids"],
                         report["balance_only_entry_ids"])
        self.assertEqual(built["manifest"]["ledger"]["reversal_entry_ids"],
                         report["reversal_entry_ids"])

    def test_every_exported_entry_balances_and_the_journal_balances(self):
        built = self.download()
        members = self.members(built)
        entries = self.rows(members["journal_entries.csv"])
        lines = self.rows(members["journal_lines.csv"])
        self.assertTrue(entries, "the book has posted journal activity")
        for entry in entries:
            self.assertEqual(self.cents(entry["debit_total_cents"]),
                             self.cents(entry["credit_total_cents"]), entry["entry_id"])
            self.assertEqual(entry["balanced"], "true", entry["entry_id"])
            self.assertEqual(
                sum(1 for line in lines if line["entry_id"] == entry["entry_id"]),
                int(entry["line_count"]), entry["entry_id"])
        self.assertTrue(built["manifest"]["ledger"]["journal_balanced"])
        self.assertTrue(built["manifest"]["ledger"]["every_entry_balanced"])
        self.assertEqual(built["manifest"]["ledger"]["unbalanced_entry_ids"], [])
        self.assertEqual(
            sum(self.cents(line["amount_cents"]) for line in lines if line["direction"] == "debit"),
            sum(self.cents(line["amount_cents"]) for line in lines if line["direction"] == "credit"))

    def test_two_bands_are_carried_so_prior_period_representation_survives(self):
        built = self.download()
        members = self.members(built)
        lines = self.rows(members["journal_lines.csv"])
        self.assertEqual({line["band"] for line in lines}, {"opening", "period"})
        carried = [line for line in lines if line["band"] == "opening"]
        self.assertTrue(all(line["economic_date"] < APRIL_START.isoformat()
                            for line in carried))
        bank = self.row_by_code(members, bank_code(self))
        self.assertEqual(self.cents(bank["opening_balance_cents"]), OPENING_BANK)
        self.assertEqual(self.cents(bank["ending_balance_cents"]),
                         self.cents(bank["opening_balance_cents"])
                         + self.cents(bank["period_movement_cents"]))
        # The reviewed opening anchors and their balance-only chains are named.
        anchors = self.rows(members["opening_balances.csv"])
        self.assertTrue(anchors)
        self.assertTrue(any(row["row_type"] == "opening_anchor"
                            and row["account_id"] == str(self.bank.pk)
                            and self.cents(row["closing_balance_cents"]) == OPENING_BANK
                            for row in anchors))
        self.assertTrue(all(row["ownership"] == "business" for row in anchors),
                        "a personal register balance is not a business figure")

    def row_by_code(self, members, code):
        return next(row for row in self.rows(members["trial_balance.csv"])
                    if row["code"] == code)

    def test_splits_and_correction_lineage_stay_exact(self):
        built = self.download()
        members = self.members(built)
        entries = {row["entry_id"]: row for row in self.rows(members["journal_entries.csv"])}
        lines = self.rows(members["journal_lines.csv"])
        # The walkthrough re-split ($60/$40 -> $70/$30) reads as its whole chain:
        # a reversal and a linked replacement, both still posted and counted.
        corrections = [row for row in entries.values() if row["entry_type"] == "correction"]
        reversals = [row for row in entries.values() if row["entry_type"] == "reversal"]
        self.assertTrue(corrections and reversals)
        self.assertTrue(any(row["replaces_entry_id"] for row in corrections))
        self.assertTrue(any(row["reversed_by_entry_ids"] for row in entries.values()))
        # The corrected business part is in the journal at its exact amount.
        self.assertIn(7000, {self.cents(line["amount_cents"]) for line in lines
                             if line["code"] == "5000"})
        self.assertIn(25000, {self.cents(line["amount_cents"]) for line in lines
                              if line["code"] == "5000"})
        # Personal funding of a business expense posts as an owner contribution.
        contribution = [line for line in lines if line["code"] == "3000"]
        self.assertTrue(contribution)
        # A transfer or reserve move is never income or expense.
        for line in lines:
            if line["event_key"] in ("evt-synthetic-settlement-1",
                                     "evt-synthetic-reserve-1",
                                     "evt-synthetic-draw-1",
                                     "evt-synthetic-contribution-1"):
                self.assertNotIn(line["code"], ("4000", "5000"), line["line_id"])

    def test_operational_records_are_scoped_to_the_window_and_its_links(self):
        built = self.download()
        members = self.members(built)
        invoices = self.rows(members["invoices.csv"])
        self.assertTrue(invoices)
        invoice = next(row for row in invoices if row["invoice_id"] == str(self.invoice.pk))
        self.assertEqual(invoice["issue_date"], self.invoice.issue_date.isoformat())
        self.assertEqual(invoice["derived_total_cents"], str(self.invoice.frozen_total_cents))
        # An issued, unpaid invoice is a receivable here and never a posted
        # receivable in the journal (cash basis).
        self.assertEqual(invoice["derived_balance_cents"], invoice["derived_total_cents"])
        self.assertEqual(invoice["derived_payment_status"], "unpaid")
        self.assertNotIn("1200", {row["code"] for row in
                                  self.rows(members["journal_lines.csv"])})
        # The unbilled week is visible as unbilled.
        weeks = {row["work_week_id"]: row for row in self.rows(members["work_weeks.csv"])}
        self.assertEqual(weeks[str(self.unbilled_week.pk)]["unbilled"], "true")
        self.assertEqual(weeks[str(self.billed_week.pk)]["unbilled"], "false")
        # The window also carries the records the window's records link to.
        payments = self.rows(members["client_payments.csv"])
        self.assertTrue(any(row["payment_id"] == str(self.payment.pk)
                            for row in payments))
        self.assertTrue(any(row["movement_id"] == str(self.resolved_row.pk)
                            for row in self.rows(members["register_movement_claims.csv"])))

    def test_coverage_lineage_and_unresolved_items_travel_with_the_book(self):
        built = self.download()
        members = self.members(built)
        coverage = self.rows(members["statement_coverage.csv"])
        self.assertTrue(coverage)
        personal = next(row for row in coverage
                        if row["account_id"] == str(self.personal_card.pk))
        # The accepted M7-001 rule: a personal register that carried business
        # activity is named with its scope group and activity kinds.
        self.assertEqual(personal["scope_group"], "personal_funding")
        self.assertTrue(personal["business_activity_kinds"])
        reasons = self.rows(members["coverage_reasons.csv"])
        self.assertTrue(any(row["coverage_scope"] == "cumulative_history"
                            for row in reasons))
        unresolved = self.rows(members["unresolved_items.csv"])
        kinds = {row["item_kind"] for row in unresolved}
        self.assertIn("unreviewed_expense_capture", kinds)
        self.assertIn("unresolved_register_row", kinds)
        named = {row["reference_id"]: row for row in unresolved
                 if row["item_kind"] == "unresolved_register_row"}
        # The register row on the personal card that *carried business activity*
        # is named, because the accepted M7-001 rule requires it for a Partial
        # judgment. Its amount is a personal register figure, so it travels as a
        # reference, not as a business amount (V1_PORTABILITY rule 6).
        self.assertIn(str(self.funding_row.pk), named)
        self.assertEqual(named[str(self.funding_row.pk)]["amount_cents"], "")
        # A row on an account excluded entirely is not a business coverage
        # trigger, so it is not named here either: the account itself is absent.
        self.assertNotIn(str(self.personal_row.pk), named)
        lineage = self.rows(members["posting_lineage.csv"])
        self.assertTrue(lineage)
        self.assertTrue(any(row["reverses_entry_id"] or row["replaces_entry_id"]
                            for row in lineage))
        self.assertTrue(self.rows(members["evidence_links.csv"]))


# ---------------------------------------------------------------------------
# Privacy: the default business package is the business book, nothing else.
# ---------------------------------------------------------------------------


class BusinessPackagePrivacyTests(ExportBookTestBase):
    def test_personal_balances_and_personal_register_files_are_absent(self):
        members = self.members(self.download())
        for name in ("personal_accounts.csv", "register_movements.csv",
                     "classification_decisions.csv"):
            self.assertNotIn(name, members)
        tracked = self.rows(members["tracked_accounts.csv"])
        personal = [row for row in tracked if row["ownership"] == "personal"]
        self.assertTrue(personal, "personal registers are named for coverage")
        for row in personal:
            self.assertEqual(row["opening_balance_cents"], "", row["account_id"])
        text = self.all_business_text(members)
        self.assertNotIn(f"opening::{self.personal_bank.pk}", text)
        self.assertNotIn(f"opening::{self.personal_card.pk}", text)
        # A derived *register* balance is a personal figure, so the column never
        # appears in a business file. invoices.csv carries a derived invoice
        # balance, which is a business receivable figure, so the scan names the
        # balance-bearing files rather than pretending no derived figure exists.
        for name in ("tracked_accounts.csv", "statement_coverage.csv",
                     "coverage_reasons.csv", "unresolved_items.csv",
                     "opening_balances.csv", "journal_entries.csv",
                     "journal_lines.csv", "trial_balance.csv",
                     "trial_balance_totals.csv", "evidence_manifest.csv",
                     "README.md"):
            self.assertNotIn("derived_balance_cents", members[name].decode("utf-8"),
                             name)

    def test_a_reviewed_wholly_personal_purchase_and_its_receipt_stay_out(self):
        members = self.members(self.download())
        text = self.all_business_text(members)
        self.assertNotIn("Synthetic personal-only supplier", text)
        capture_ids = {row["capture_id"] for row in self.rows(members["expense_captures.csv"])}
        self.assertNotIn(str(self.personal_only_capture.pk), capture_ids)
        review_ids = {row["capture_id"] for row in self.rows(members["expense_reviews.csv"])}
        self.assertNotIn(str(self.personal_only_capture.pk), review_ids)
        manifest = self.members(self.download())["manifest.json"].decode("utf-8")
        self.assertIn("personal-only", manifest)
        # Its receipt is declared, not silently dropped.
        rows = self.evidence_rows(members)
        withheld = next(row for row in rows
                        if row["source_id"] == str(self.personal_only_receipt.pk))
        self.assertEqual(withheld["included"], "false")
        self.assertEqual(withheld["withheld_reason"],
                         evidence.REASON_PERSONAL_ONLY_EVIDENCE)
        # The file itself is readable: it is withheld for privacy, not because
        # the bytes are wrong, and the manifest says which of the two it is.
        self.assertEqual(withheld["integrity_status"], evidence.STATUS_AVAILABLE)
        self.assertEqual(withheld["preselected_by_default"], "false")
        self.assertIn("wholly personal", withheld["reason_text"])
        self.assertNotIn(withheld["attachment_id"], self.source_members(members))

    def test_no_personal_statement_bytes_and_no_row_level_personal_data(self):
        members = self.members(self.download())
        rows = self.evidence_rows(members)
        for row in rows:
            if (row["account_ownership"] == "personal"
                    and row["kind"] in (evidence.KIND_STATEMENT_PDF,
                                        evidence.KIND_STATEMENT_CSV)):
                self.assertEqual(row["included"], "false", row["attachment_id"])
                # The privacy line is the reason a personal statement stays out;
                # an unreadable file is reported beside it, never instead of it.
                self.assertEqual(row["withheld_reason"],
                                 evidence.REASON_MIXED_USE_STATEMENT,
                                 row["attachment_id"])
                self.assertIn("personal activity", row["reason_text"])
                self.assertNotIn(row["attachment_id"], self.source_members(members))
        self.assertEqual(
            self.source_members(members),
            {row["archive_path"] for row in rows if row["included"] == "true"})
        # Row-level personal register data is absent from the business files.
        import_rows = self.rows(members["statement_import_rows.csv"])
        self.assertTrue(import_rows)
        self.assertEqual({row["ownership"] for row in import_rows}, {"business"})
        self.assertNotIn(PERSONAL_ROW_TEXT, self.all_business_text(members))
        claims = self.rows(members["register_movement_claims.csv"])
        self.assertTrue(all(row["ownership"] == "business" for row in claims))

    def test_business_evidence_of_the_window_is_preselected(self):
        members = self.members(self.download())
        rows = {row["attachment_id"]: row for row in self.evidence_rows(members)}
        invoice_pdf = next(row for row in rows.values()
                           if row["kind"] == evidence.KIND_INVOICE_PDF)
        self.assertEqual(invoice_pdf["preselected_by_default"], "true")
        self.assertEqual(invoice_pdf["included"], "true")
        card_receipt = rows[f"{evidence.KIND_EXPENSE_RECEIPT}-{self.card_receipt.pk}"]
        self.assertEqual(card_receipt["preselected_by_default"], "true")
        self.assertEqual(card_receipt["integrity_status"], evidence.STATUS_AVAILABLE)
        self.assertEqual(card_receipt["included"], "true")
        bank_statement = next(row for row in rows.values()
                              if row["kind"] == evidence.KIND_STATEMENT_PDF
                              and row["account_id"] == str(self.bank.pk))
        self.assertEqual(bank_statement["included"], "true")
        # The bytes in the ZIP are the bytes the books pinned.
        payload = members[card_receipt["archive_path"]]
        self.assertEqual(hashlib.sha256(payload).hexdigest(),
                         self.card_receipt.sha256_hex)
        self.assertEqual(payload, CARD_RECEIPT_BYTES)

    def test_an_unreviewed_capture_is_withheld_and_named_as_a_pending_review(self):
        members = self.members(self.download())
        rows = {row["attachment_id"]: row for row in self.evidence_rows(members)}
        row = rows[f"{evidence.KIND_EXPENSE_RECEIPT}-{self.unreviewed_receipt.pk}"]
        self.assertEqual(row["preselected_by_default"], "false")
        self.assertEqual(row["included"], "false")
        self.assertEqual(row["withheld_reason"], evidence.REASON_UNREVIEWED_CAPTURE)
        self.assertIn("reviewed business purpose", row["reason_text"])
        unresolved = {row["reference_id"]: row
                      for row in self.rows(members["unresolved_items.csv"])
                      if row["item_kind"] == "unreviewed_expense_capture"}
        self.assertIn(str(self.unreviewed_capture.pk), unresolved)

    def test_a_deselected_attachment_is_declared_and_a_forced_inclusion_is_refused(self):
        preview = self.preview()
        invoice_pdf = next(row for row in preview["evidence"]
                           if row["kind"] == evidence.KIND_INVOICE_PDF)
        decisions = {invoice_pdf["attachment_id"]: False}
        members = self.members(self.download(decisions=decisions))
        self.assertNotIn(invoice_pdf["archive_path"], members)
        row = next(item for item in self.evidence_rows(members)
                   if item["attachment_id"] == invoice_pdf["attachment_id"])
        self.assertEqual(row["included"], "false")
        self.assertEqual(row["withheld_reason"], evidence.REASON_OWNER_DESELECTED)
        # What may be removed is not what may be forced in.
        personal_statement = next(row for row in preview["evidence"]
                                  if row["kind"] == evidence.KIND_STATEMENT_PDF
                                  and row["account_ownership"] == "personal")
        with self.assertRaises(evidence.ExportEvidenceInputError) as refused:
            self.preview(decisions={personal_statement["attachment_id"]: True})
        self.assertIn("cannot be included", str(refused.exception))

    def test_the_personal_package_is_a_separate_opt_in_archive(self):
        built = self.download(package=evidence.PACKAGE_PERSONAL)
        members = self.members(built)
        manifest = built["manifest"]
        self.assertEqual(manifest["archive_kind"], "personal-register")
        for name in ("personal_accounts.csv", "register_movements.csv",
                     "classification_decisions.csv", "statement_import_rows.csv"):
            self.assertIn(name, members)
        # The business journal and business evidence are not in this package.
        for name in ("journal_entries.csv", "journal_lines.csv", "trial_balance.csv",
                     "invoices.csv", "expense_captures.csv"):
            self.assertNotIn(name, members)
        self.assertNotIn(f"{evidence.KIND_INVOICE_PDF}-",
                         self.source_members(members))
        accounts = {row["account_id"]: row
                    for row in self.rows(members["personal_accounts.csv"])}
        self.assertIn(str(self.personal_bank.pk), accounts)
        self.assertIn(str(self.personal_card.pk), accounts)
        self.assertNotIn(str(self.bank.pk), accounts)
        # A personal balance is a personal figure, derived and labelled as such.
        personal_bank = accounts[str(self.personal_bank.pk)]
        self.assertEqual(self.cents(personal_bank["anchor_closing_balance_cents"]),
                         OPENING_PERSONAL_BANK)
        self.assertEqual(
            self.cents(personal_bank["derived_balance_cents"]),
            OPENING_PERSONAL_BANK + PERSONAL_ROW_CENTS)
        self.assertIn("personal figure", personal_bank["balance_note"])
        # The opt-in package carries the personal statements the owner chose.
        rows = self.evidence_rows(members)
        personal_files = [row for row in rows
                          if row["account_ownership"] == "personal"]
        self.assertTrue(personal_files)
        for row in personal_files:
            self.assertEqual(row["included"], "true", row["attachment_id"])
            self.assertEqual(row["integrity_status"], evidence.STATUS_AVAILABLE)
        self.assertIn(PERSONAL_ROW_TEXT,
                      members["register_movements.csv"].decode("utf-8"))
        # The wholly personal decision is carried here, with its audited no-post
        # decision, and never as a business posting.
        decisions = self.rows(members["classification_decisions.csv"])
        personal_review = next(row for row in decisions
                               if row["capture_id"] == str(self.personal_only_capture.pk))
        self.assertEqual(personal_review["classification"], EXPENSE_CLASS_PERSONAL)
        self.assertEqual(self.cents(personal_review["personal_cents"]),
                         PERSONAL_ONLY_CENTS)
        self.assertEqual(self.cents(personal_review["business_cents"]), 0)
        # ...and the two packages are genuinely separate archives. They may share
        # a *file name* where both packages legitimately need that record view —
        # the register/statement link files, each package's own
        # evidence_manifest.csv, README.md and manifest.json — but no journal,
        # invoice, expense or source-evidence member does, and the bytes are two
        # different ZIPs.
        business = self.members(self.download())
        shared = set(business) & set(members)
        for name in shared:
            self.assertFalse(name.startswith("source-evidence/"), name)
            self.assertNotIn(name, ("journal_entries.csv", "journal_lines.csv",
                                    "trial_balance.csv", "invoices.csv",
                                    "invoice_versions.csv", "expense_captures.csv",
                                    "expense_reviews.csv",
                                    "posting_lineage.csv"), name)
        self.assertIn("journal_lines.csv", business)
        self.assertNotIn("personal_accounts.csv", business)
        self.assertNotEqual(built["bytes"], self.download()["bytes"])


# ---------------------------------------------------------------------------
# Privacy-review findings: one sentinel per finding, scanned across the package.
# ---------------------------------------------------------------------------


class BusinessPackagePersonalDetailTests(ExportBookTestBase):
    """The independent M7-004 privacy-review findings, each asserted as a named
    sentinel value across *every* decoded ZIP member and the preview.

    A privacy claim is worth only what its scan covers. Each test here names a
    fact that belongs to a personal register and to no business record, first
    proves the fact is really in the books (so its absence from the archive is a
    withholding rather than a fixture accident), then proves it is absent from
    every CSV member, every member name, ``manifest.json``, ``README.md`` and the
    preview the owner approves — and proves what replaced it: a privacy-safe
    identity, coverage date or integrity hash, plus a disclosed reason in the
    file that withheld it. The opt-in personal package is checked for the same
    sentinels, where each fact must still be present.
    """

    # --- sentinel helpers ----------------------------------------------------
    def personal_text_sentinels(self) -> dict:
        """Each personal-only fact, labelled with the finding it answers.

        None of these may appear anywhere in the default business package: not
        in a CSV cell, not in a ZIP member name, not in the manifest, not in the
        README, and not in the preview the owner approves."""
        names = self.personal_document_names()
        return {
            "mixed-use register statement file name": names[0],
            "personal-only register statement file name": names[1],
            "wholly personal purchase receipt file name": names[2],
            "wholly personal purchase vendor": PERSONAL_ONLY_VENDOR,
            "wholly personal purchase purpose": PERSONAL_ONLY_PURPOSE,
            "personal-only register row text": PERSONAL_ROW_TEXT,
            "mixed-use register row text": FUNDING_ROW_TEXT,
        }

    def personal_package_sentinels(self) -> dict:
        """The same facts, asserted the other way round.

        ``V1_PORTABILITY.md`` item 6 promises the opt-in personal package "the
        full register and classification/split links", and the withholding is a
        boundary rather than a deletion: every fact the business package withheld
        must be carried by the package that is about the owner's own registers,
        including the wholly personal purchase's own vendor and purpose."""
        return self.personal_text_sentinels()

    def readable_members(self, members) -> dict:
        """Every member a reviewer can read as text, keyed by member name."""
        return {name: payload.decode("utf-8", "replace")
                for name, payload in members.items()
                if not name.startswith("source-evidence/")}

    def assert_no_personal_fact(self, members) -> None:
        """No sentinel survives in a member name, a member's text, or the
        preview that the download approval is bound to."""
        sentinels = self.personal_text_sentinels()
        for name, text in self.readable_members(members).items():
            for label, needle in sentinels.items():
                self.assertNotIn(needle, text, f"{label} leaked into {name}")
        for name in members:
            for label, needle in sentinels.items():
                self.assertNotIn(needle, name, f"{label} leaked into member {name}")
        preview = json.dumps(self.preview(), sort_keys=True, default=str)
        for label, needle in sentinels.items():
            self.assertNotIn(needle, preview, f"{label} leaked into the preview")

    def rows_by_account(self, members, name: str) -> list:
        """Every row of one member that names an account."""
        return [row for row in self.rows(members[name]) if row.get("account_id")]

    # --- the findings --------------------------------------------------------
    def test_the_withheld_personal_facts_are_real_book_facts(self):
        """A privacy test is worthless if its sentinel was never recorded."""
        for account in (self.personal_card, self.personal_bank):
            record = self.pdfs[account.pk]
            self.assertTrue(record.original_filename)
            self.assertTrue(record.file_sha256)
        self.assertEqual(self.personal_only_capture.vendor, PERSONAL_ONLY_VENDOR)
        self.assertEqual(self.personal_only_capture.business_purpose,
                         PERSONAL_ONLY_PURPOSE)
        self.assertEqual(self.personal_only_receipt.filename,
                         PERSONAL_RECEIPT_NAME)
        self.assertEqual(self.personal_row.description, PERSONAL_ROW_TEXT)
        self.assertEqual(self.funding_row.description, FUNDING_ROW_TEXT)
        # The mixed purchase really does carry a personal side, and the personal
        # registers really do carry balances the business book must not repeat.
        self.assertEqual(self.personal_charge.amount_cents, 10000)
        self.assertEqual(ExpenseReview.objects.get(
            capture_id=self.personal_charge.pk).personal_cents, 4000)
        self.assertEqual(OPENING_PERSONAL_BANK, 50000)

    def test_no_business_member_or_preview_names_a_personal_document(self):
        members = self.members(self.download())
        self.assert_no_personal_fact(members)
        # The withheld files are still declared, by stable identity only.
        for row in self.evidence_rows(members):
            if row["account_ownership"] != "personal":
                continue
            self.assertEqual(row["included"], "false", row["attachment_id"])
            self.assertEqual(row["original_filename"], "", row["attachment_id"])
            self.assertEqual(row["archive_path"], "", row["attachment_id"])
            self.assertIn("personal detail", row["filename_withheld_reason"],
                          row["attachment_id"])
            self.assertNotIn("(", row["source_label"], row["attachment_id"])
            self.assertTrue(row["withheld_reason"], row["attachment_id"])
            self.assertTrue(row["reason_text"], row["attachment_id"])
            # A declared file is not a shipped file.
            self.assertNotIn(row["attachment_id"],
                             {name.split("/")[-1].split("--")[0]
                              for name in self.source_members(members)})
        self.assertEqual(self.source_members(members),
                         {row["archive_path"] for row in self.evidence_rows(members)
                          if row["included"] == "true"})

    def test_a_personal_only_register_contributes_no_row_to_the_business_book(self):
        members = self.members(self.download())
        excluded = str(self.personal_bank.pk)
        # The two files that legitimately name a personal-only register are the
        # scope declaration (tracked_accounts.csv, which the accepted M7-001 rule
        # requires) and the withholding declaration (evidence_manifest.csv, so a
        # withheld file cannot vanish silently, V1_PORTABILITY acceptance 6).
        declarations = ("tracked_accounts.csv", "evidence_manifest.csv")
        for name in self.readable_members(members):
            if not name.endswith(".csv"):
                continue
            rows = self.rows_by_account(members, name)
            if not rows or "account_id" not in rows[0]:
                continue
            found = [row for row in rows if row["account_id"] == excluded]
            if name in declarations:
                for row in found:
                    # A personal-only register is named, and nothing else: no
                    # balance, no institution, no card digits, no file identity.
                    for column in ("opening_balance_cents", "institution", "last4"):
                        if column in row:
                            self.assertEqual(row[column], "", f"{name}.{column}")
                    self.assertEqual(row["scope_group"], "personal_excluded", name)
                    if name == "evidence_manifest.csv":
                        self.assertEqual(row["included"], "false", name)
                        self.assertTrue(row["withheld_reason"], name)
                        self.assertEqual(row["original_filename"], "", name)
                        self.assertEqual(row["archive_path"], "", name)
                        self.assertEqual(row["reviewed_periods"], "", name)
                        self.assertTrue(row["filename_withheld_reason"], name)
                continue
            self.assertEqual(found, [], name)
        self.assert_no_personal_fact(members)

    def test_a_personal_register_s_reconciliation_words_and_balance_are_withheld(self):
        members = self.members(self.download())
        personal_id = str(self.personal_card.pk)
        business_ids = {str(self.bank.pk), str(self.card.pk), str(self.reserve.pk)}
        withheld_columns = {
            "statement_reconciliations.csv": ("note", "prior_review_note"),
            "statement_reconciliation_reviews.csv": (
                "review_reason", "statement_balance_cents", "coverage_ranges",
                "evidence_filename", "evidence_lineage"),
        }
        for name, columns in withheld_columns.items():
            rows = self.rows_by_account(members, name)
            self.assertTrue(rows, name)
            personal = [row for row in rows if row["account_id"] == personal_id]
            self.assertTrue(personal, f"{name} keeps the personal funding register")
            for row in personal:
                for column in columns:
                    self.assertEqual(row[column], "", f"{name}.{column}")
                self.assertIn("personal detail",
                              row[next(k for k in row if k.endswith(
                                  "withheld_reason"))], row["reconciliation_id"])
            # A business register keeps the same facts: the withholding is a
            # privacy boundary, not a general loss of the audit trail.
            reason_column = next(k for k in rows[0] if k.endswith("withheld_reason"))
            for row in rows:
                if row["account_id"] not in business_ids:
                    continue
                self.assertEqual(row[reason_column], "", row["reconciliation_id"])
                self.assertTrue(row["reviewed_at"], row["reconciliation_id"])
                if name == "statement_reconciliation_reviews.csv":
                    self.assertTrue(row["reviewer"], row["review_id"])
                    for column in columns:
                        self.assertNotEqual(row[column], "", f"{name}.{column}")
                else:
                    self.assertTrue(row["reviewed_by"], row["reconciliation_id"])
                    self.assertTrue(row["note"], row["reconciliation_id"])
                    self.assertTrue(row["evidence_ids"], row["reconciliation_id"])
        # The privacy-safe link the accepted M7-004 rule requires survives: the
        # personal register's evidence identity and period dates remain, while
        # its private file fingerprint stays out of the business book.
        reviews = [row for row in self.rows_by_account(
            members, "statement_reconciliation_reviews.csv")
            if row["account_id"] == personal_id]
        self.assertTrue(reviews)
        for row in reviews:
            self.assertTrue(row["evidence_id"], row["review_id"])
            self.assertEqual(row["evidence_sha256"], "", row["review_id"])
            self.assertTrue(row["period_start"] and row["period_end"], row["review_id"])
        self.assertEqual({row["evidence_id"] for row in reviews},
                         {str(self.pdfs[self.personal_card.pk].evidence_id)})
        self.assert_no_personal_fact(members)

    def test_the_personal_side_of_a_personally_funded_purchase_is_withheld(self):
        members = self.members(self.download())
        capture_id = str(self.personal_charge.pk)
        # The review row carries the reviewed split ($60/$40); the correction row
        # carries the corrected business part ($70) the journal actually posts.
        expected_business = {"expense_captures.csv": 6000,
                             "expense_reviews.csv": 6000,
                             "expense_corrections.csv": 7000}
        cells = {
            "expense_captures.csv": ("amount_cents", "reviewed_personal_cents"),
            "expense_reviews.csv": ("capture_amount_cents", "personal_cents"),
            "expense_corrections.csv": ("amount_cents", "personal_cents"),
        }
        for name, columns in cells.items():
            row = next(row for row in self.rows(members[name])
                       if row["capture_id"] == capture_id)
            self.assertEqual(row["funding_ownership"], "personal", name)
            for column in columns:
                self.assertEqual(row[column], "", f"{name}.{column}")
            reason = next(k for k in row if k.endswith("withheld_reason"))
            self.assertIn("personal-register detail", row[reason], name)
            # The confirmed business side stays, at its exact amount, with its
            # posting lineage intact: the withholding removes a personal figure,
            # not the business posting it stands for.
            self.assertEqual(self.cents(row.get("business_cents")
                                        or row.get("reviewed_business_cents")),
                             expected_business[name], name)
            self.assertTrue(row["journal_entry_ids"], name)
        # The personal side of the split is not carried anywhere else either: on
        # a personally funded capture every personal-split cell is withheld.
        for name in cells:
            for row in self.rows(members[name]):
                if row.get("funding_ownership") != "personal":
                    continue
                for column, value in row.items():
                    if column.endswith("personal_cents"):
                        self.assertEqual(value, "", f"{name}.{column}")
        lines = self.rows(members["journal_lines.csv"])
        self.assertIn(7000, {self.cents(line["amount_cents"]) for line in lines
                             if line["code"] == "5000"})
        self.assertIn(7000, {self.cents(line["amount_cents"]) for line in lines
                             if line["code"] == "3100"})
        self.assert_no_personal_fact(members)

    def test_a_personal_statement_import_keeps_provenance_but_not_its_file(self):
        members = self.members(self.download())
        rows = self.rows_by_account(members, "statement_imports.csv")
        personal = next(row for row in rows
                        if row["account_id"] == str(self.personal_card.pk))
        business = next(row for row in rows
                        if row["account_id"] == str(self.bank.pk))
        # Privacy-safe provenance stays without the private file fingerprint.
        for column in ("import_id", "request_id", "profile_id", "mapping_hash",
                       "row_count"):
            self.assertTrue(personal[column], column)
        for column in ("file_sha256", "byte_length", "file_errors"):
            self.assertEqual(personal[column], "", column)
        # The personal register's own file name, header row and column mapping
        # are withheld, and the withholding says why.
        for column in ("original_filename", "header", "mapping"):
            self.assertEqual(personal[column], "", column)
        self.assertIn("personal detail", personal["personal_file_withheld_reason"])
        self.assertEqual(personal["row_data_included"], "false")
        self.assertEqual(personal["archive_path"], "")
        # A business import keeps all of it.
        for column in ("original_filename", "header", "mapping"):
            self.assertTrue(business[column], column)
        self.assertEqual(business["personal_file_withheld_reason"], "")
        self.assertEqual(business["row_data_included"], "true")
        # A personal-only register contributes no import row at all.
        self.assertNotIn(str(self.personal_bank.pk),
                         {row["account_id"] for row in rows})
        self.assert_no_personal_fact(members)

    def test_personal_statement_fingerprints_do_not_appear_in_business_archive(self):
        statement = self.pdfs[self.personal_card.pk]
        pdf_bytes = b"%PDF-1.4 distinct private statement for archive test\n%%EOF\n"
        pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()
        with open(os.path.join(str(settings.DATA_DIR), evidence_store.STORAGE_DIR_NAME,
                               statement.storage_key), "wb") as stream:
            stream.write(pdf_bytes)
        type(statement).objects.filter(pk=statement.pk).update(
            file_sha256=pdf_hash, byte_length=len(pdf_bytes))
        imports = list(StatementImport.objects.filter(profile__account=self.personal_card))
        fingerprints = {pdf_hash}
        for record in imports:
            contents = (f"date,description,amount\nprivate-{record.pk},x,1\n").encode()
            digest = hashlib.sha256(contents).hexdigest()
            with open(os.path.join(str(settings.DATA_DIR),
                                   statement_imports.STORAGE_DIR_NAME,
                                   record.storage_key), "wb") as stream:
                stream.write(contents)
            StatementImport.objects.filter(pk=record.pk).update(
                file_sha256=digest, byte_length=len(contents))
            fingerprints.add(digest)
        members = self.members(self.download())
        preview = json.dumps(self.preview(), sort_keys=True, default=str)
        for fingerprint in fingerprints:
            self.assertTrue(fingerprint)
            self.assertNotIn(fingerprint, preview)
            for name, content in self.readable_members(members).items():
                self.assertNotIn(fingerprint, content, name)

    def test_the_preview_declares_each_withholding_without_personal_detail(self):
        preview = self.preview()
        personal_rows = [row for row in preview["evidence"]
                         if row["account_ownership"] == "personal"]
        self.assertTrue(personal_rows)
        for row in personal_rows:
            self.assertFalse(row["include"], row["attachment_id"])
            self.assertFalse(row["preselected"], row["attachment_id"])
            self.assertIsNone(row["original_filename"], row["attachment_id"])
            self.assertIsNone(row["archive_path"], row["attachment_id"])
            self.assertIsNone(row["locator"], row["attachment_id"])
            self.assertIn("personal detail", row["filename_withheld_reason"],
                          row["attachment_id"])
            self.assertTrue(row["withheld_reason"], row["attachment_id"])
            self.assertTrue(row["reason_text"], row["attachment_id"])
            # Integrity is still reported: withheld for privacy, not unreadable.
            self.assertEqual(row["integrity_status"], evidence.STATUS_AVAILABLE,
                             row["attachment_id"])
        # A wholly personal purchase is not described by the business preview.
        receipt = next(row for row in personal_rows
                       if row["kind"] == evidence.KIND_EXPENSE_RECEIPT)
        self.assertIsNone(receipt["capture_vendor"], receipt["attachment_id"])
        self.assertIsNone(receipt["capture_date"], receipt["attachment_id"])
        self.assertIsNone(receipt["personal_cents"], receipt["attachment_id"])
        # A personal-only register contributes no coverage metadata either.
        excluded = [row for row in personal_rows
                    if row["scope_group"] == "personal_excluded"]
        self.assertTrue(excluded)
        for row in excluded:
            self.assertIsNone(row["reviewed_periods"], row["attachment_id"])
        self.assert_no_personal_fact(self.members(self.download()))

    def test_the_personal_funding_register_keeps_the_coverage_facts_the_rule_requires(self):
        """The other half of the boundary: what stays.

        The accepted M7-001 coverage rule judges a window partly through the
        personal funding register, so the business book must still carry that
        register's coverage dates, statuses, day counts and integrity links — with
        its own words, balances, files and row text removed. A privacy fix that
        threw those facts away would quietly turn a provable window into an
        unprovable one."""
        members = self.members(self.download())
        coverage = self.rows_by_account(members, "statement_coverage.csv")
        personal = next(row for row in coverage
                        if row["account_id"] == str(self.personal_card.pk))
        self.assertEqual(personal["ownership"], "personal")
        self.assertEqual(personal["scope_group"], "personal_funding")
        self.assertTrue(personal["triggers_coverage"], "coverage still reads this register")
        self.assertTrue(personal["checkpoint_status"], personal["account_id"])
        day_summary = json.loads(personal["day_summary"])
        self.assertTrue(day_summary["requested_days"])
        periods = json.loads(personal["reviewed_periods"])
        self.assertTrue(periods)
        for period in periods:
            self.assertTrue(period["period_start"] and period["period_end"], period)
            self.assertTrue(period["effective_status"], period)
            self.assertTrue(period["lineage_kind"], period)
            self.assertIn("reconciliation_id", period, period)
            self.assertIsNone(period["latest_review_reason"], period)
        # A personal-only register contributes no coverage row, and no reason row.
        excluded = str(self.personal_bank.pk)
        self.assertNotIn(excluded, {row["account_id"] for row in coverage})
        reasons = self.rows(members["coverage_reasons.csv"])
        self.assertIn(str(self.personal_card.pk), {row["account_id"] for row in reasons})
        self.assertNotIn(excluded, {row["account_id"] for row in reasons})
        # Its unresolved register row is still named, without its amount.
        unresolved = [row for row in self.rows(members["unresolved_items.csv"])
                      if row["item_kind"] == "unresolved_register_row"]
        self.assertTrue(unresolved)
        for row in unresolved:
            if row["account_id"] == str(self.personal_card.pk):
                self.assertEqual(row["amount_cents"], "", row["reference_id"])
        self.assertNotIn(excluded, {row["account_id"] for row in unresolved})
        # The business postings that register funded are in the ledger with the
        # owner-funding side spelled out: the reversed $60, the corrected $70
        # expense and the $70 Owner Contribution that funded it.
        lines = self.rows(members["journal_lines.csv"])
        expense = [line for line in lines if line["code"] == "5000"
                   and line["event_key"] == "evt-expense-2"]
        self.assertEqual([(line["direction"], self.cents(line["amount_cents"]))
                          for line in expense],
                         [("debit", 6000), ("credit", 6000), ("debit", 7000)])
        contribution = [line for line in lines if line["code"] == "3100"
                        and line["event_key"] == "evt-expense-2"]
        self.assertEqual(sorted((line["direction"], self.cents(line["amount_cents"]))
                                for line in contribution),
                         [("credit", 6000), ("credit", 7000), ("debit", 6000)],
                         "the owner-funding side of the corrected purchase")
        self.assert_no_personal_fact(members)

    def test_the_business_package_carries_no_personal_account_identifier(self):
        # The fixture's personal registers name their institution and card digits
        # the way a real one would; the business book has no need of either.
        for account in (self.personal_card, self.personal_bank):
            account.institution = PERSONAL_INSTITUTION
            account.last4 = PERSONAL_LAST4
            account.save()
        members = self.members(self.download())
        text = self.all_business_text(members)
        self.assertNotIn(PERSONAL_INSTITUTION, text)
        # A card's last four digits are checked cell by cell: a four-digit string
        # is also a valid run of hex digits, and the manifest is full of digests.
        for name, payload in members.items():
            if not name.endswith(".csv"):
                continue
            for row in self.rows(payload):
                if row.get("last4"):
                    self.assertNotEqual(row["last4"], PERSONAL_LAST4, name)
        for row in self.rows(members["tracked_accounts.csv"]):
            self.assertEqual(row["institution"], "", row["account_id"])
            self.assertEqual(row["last4"], "", row["account_id"])
        # The opt-in personal package keeps them for the registers it is about.
        personal = self.members(self.download(package=evidence.PACKAGE_PERSONAL))
        accounts = {row["account_id"]: row
                    for row in self.rows(personal["personal_accounts.csv"])}
        for account in (self.personal_card, self.personal_bank):
            row = accounts[str(account.pk)]
            self.assertEqual(row["institution"], PERSONAL_INSTITUTION)
            self.assertEqual(row["last4"], PERSONAL_LAST4)

    def test_the_opt_in_personal_package_still_carries_the_withheld_detail(self):
        """Everything the business package withheld for privacy is carried here.

        The withholding is a boundary, not a deletion: the same facts the owner
        opted out of the business book are present in the package that is about
        their own registers, with their exact amounts."""
        members = self.members(self.download(package=evidence.PACKAGE_PERSONAL))
        # The boundary invariant, stated as a set: every attachment the business
        # package withheld *because it is personal* is carried by this package.
        # A privacy withholding must not strand evidence in neither book.
        business = self.evidence_rows(self.members(self.download()))
        withheld = {row["attachment_id"] for row in business
                    if row["account_ownership"] == "personal" and row["withheld_reason"] in (
                        evidence.REASON_MIXED_USE_STATEMENT,
                        evidence.REASON_PERSONAL_ONLY_EVIDENCE,
                        evidence.REASON_RECEIPT_NOT_BUSINESS_ONLY)}
        self.assertTrue(withheld)
        carried = {row["attachment_id"] for row in self.evidence_rows(members)
                   if row["included"] == "true"}
        self.assertEqual(withheld - carried, set(),
                         "privacy-withheld evidence vanished from both packages")
        text = "\n".join(self.readable_members(members).values())
        for label, needle in self.personal_package_sentinels().items():
            self.assertIn(needle, text, f"{label} missing from the personal package")
        rows = self.evidence_rows(members)
        for row in rows:
            if row["account_ownership"] != "personal":
                continue
            self.assertEqual(row["included"], "true", row["attachment_id"])
            self.assertTrue(row["original_filename"], row["attachment_id"])
            self.assertEqual(row["filename_withheld_reason"], "", row["attachment_id"])
            self.assertEqual(row["withheld_reason"], "", row["attachment_id"])
            self.assertIn(row["archive_path"], self.source_members(members),
                          row["attachment_id"])
        # The personal registers' own documents are really in the ZIP, and the
        # wholly personal purchase's receipt is among them.
        names = self.personal_document_names()
        shipped = "\n".join(sorted(self.source_members(members)))
        for name in names:
            self.assertIn(name, shipped, name)
        # A personal-only register is described in full here: its import keeps its
        # file name, header and mapping, and its rows carry their own text.
        imports = self.rows_by_account(members, "statement_imports.csv")
        for row in imports:
            if row["ownership"] != "personal":
                continue
            for column in ("original_filename", "header", "mapping"):
                self.assertTrue(row[column], f"{row['import_id']}.{column}")
            self.assertEqual(row["personal_file_withheld_reason"], "", row["import_id"])
            self.assertEqual(row["row_data_included"], "true", row["import_id"])
        self.assertIn(str(self.personal_bank.pk),
                      {row["account_id"] for row in imports})
        movements = self.rows(members["register_movements.csv"])
        self.assertIn(PERSONAL_ROW_TEXT,
                      {row["description"] for row in movements})
        # Its reconciliation checkpoint is *not* carried here: the personal
        # package's contracted file set is the register, its imports and rows, its
        # classification decisions and its statement files. The checkpoint note,
        # statement balance, saved coverage ranges and raw evidence lineage are
        # withheld from the business book and have no personal-package member yet
        # — a remaining finding for the owner, recorded in the handoff.
        reviews = self.rows_by_account(members, "statement_reconciliation_reviews.csv") \
            if "statement_reconciliation_reviews.csv" in members else []
        reconciliations = self.rows_by_account(members, "statement_reconciliations.csv") \
            if "statement_reconciliations.csv" in members else []
        personal_accounts = {row["account_id"]: row
                             for row in self.rows(members["personal_accounts.csv"])}
        self.assertIn(str(self.personal_bank.pk), personal_accounts)
        self.assertEqual(self.cents(
            personal_accounts[str(self.personal_bank.pk)]["derived_balance_cents"]),
            72000)
        self.assertEqual(reviews, [])   # not a personal-package member (yet)
        self.assertEqual(reconciliations, [])
        # The personal side of the mixed split, and the wholly personal purchase,
        # are both carried with their exact amounts.
        decisions = self.rows(members["classification_decisions.csv"])
        review = next(row for row in decisions
                      if row["capture_id"] == str(self.personal_charge.pk)
                      and row["decision_kind"] == "expense_review")
        self.assertEqual(self.cents(review["amount_cents"]), 10000)
        self.assertEqual(self.cents(review["business_cents"]), 6000)
        self.assertEqual(self.cents(review["personal_cents"]), 4000)
        correction = next(row for row in decisions
                          if row["capture_id"] == str(self.personal_charge.pk)
                          and row["decision_kind"] == "expense_correction")
        self.assertEqual(self.cents(correction["amount_cents"]), 10000)
        self.assertEqual(self.cents(correction["personal_cents"]), 3000)
        personal_only = next(row for row in decisions
                             if row["capture_id"] == str(self.personal_only_capture.pk))
        self.assertEqual(self.cents(personal_only["personal_cents"]), 3000)
        self.assertEqual(personal_only["capture_vendor"], PERSONAL_ONLY_VENDOR)
        self.assertEqual(personal_only["business_purpose"], PERSONAL_ONLY_PURPOSE)
        self.assertEqual(personal_only["no_business_posting"], "true")



# ---------------------------------------------------------------------------
# Approval binding: a change after the preview requires a fresh preview.
# ---------------------------------------------------------------------------


class ApprovalBindingTests(ExportBookTestBase):
    def source_file(self, record) -> str:
        return os.path.join(str(settings.DATA_DIR),
                            evidence_store.STORAGE_DIR_NAME, record.storage_key)

    def test_a_source_file_that_changed_after_the_preview_is_refused(self):
        preview = self.preview()
        built_before = archive.build_export_archive(
            self.export_request(), package=evidence.PACKAGE_BUSINESS,
            decisions=None, approval=self.approval(preview))
        self.assertTrue(built_before["bytes"])
        target = self.pdfs[self.card.pk]
        path = self.source_file(target)
        with open(path, "wb") as stream:
            stream.write(PDF + b" tampered after the preview\n%%EOF\n")
        with self.assertRaises(archive.ExportApprovalError) as refused:
            archive.build_export_archive(
                self.export_request(), package=evidence.PACKAGE_BUSINESS,
                decisions=None, approval=self.approval(preview))
        self.assertIn("preview the export again", str(refused.exception).lower())
        # The new preview sees the change, and its digest is different.
        fresh = self.preview()
        self.assertNotEqual(fresh["selection_digest"], preview["selection_digest"])
        changed = next(row for row in fresh["evidence"]
                       if row["source_kind"] == "statement_reconciliation_evidence"
                       and row["source_id"] == target.pk)
        self.assertEqual(changed["integrity_status"], evidence.STATUS_CHANGED)
        self.assertEqual(changed["withheld_reason"], evidence.REASON_FILE_CHANGED)
        self.assertIn("no longer match", changed["reason_text"])
        self.assertIn(changed["attachment_id"],
                      [row["attachment_id"] for row in fresh["integrity_omissions"]])
        # The fresh approval builds, and the tampered bytes are declared, not shipped.
        rebuilt = archive.build_export_archive(
            self.export_request(), package=evidence.PACKAGE_BUSINESS,
            decisions=None, approval=self.approval(fresh))
        members = self.members(rebuilt)
        self.assertNotIn(changed["archive_path"], members)
        self.assertIn(evidence.REASON_FILE_CHANGED,
                      members["evidence_manifest.csv"].decode("utf-8"))

    def test_a_new_book_fact_after_the_preview_is_refused(self):
        preview = self.preview()
        self.receipt(self.bank, 9000, received_on=MAY_START)
        with self.assertRaises(archive.ExportApprovalError) as refused:
            archive.build_export_archive(
                self.export_request(), package=evidence.PACKAGE_BUSINESS,
                decisions=None, approval=self.approval(preview))
        self.assertIn("changed after that preview", str(refused.exception))
        fresh = self.preview()
        self.assertNotEqual(fresh["selection_digest"], preview["selection_digest"])
        self.assertTrue(archive.build_export_archive(
            self.export_request(), package=evidence.PACKAGE_BUSINESS,
            decisions=None, approval=self.approval(fresh))["bytes"])

    def test_a_changed_selection_is_not_covered_by_the_previous_approval(self):
        default = self.preview()
        deselected = next(row for row in default["evidence"]
                          if row["kind"] == evidence.KIND_INVOICE_PDF)
        decisions = {deselected["attachment_id"]: False}
        # The approval belongs to the default selection; the download that asks
        # for a different one is refused.
        with self.assertRaises(archive.ExportApprovalError):
            archive.build_export_archive(
                self.export_request(), package=evidence.PACKAGE_BUSINESS,
                decisions=decisions, approval=self.approval(default))
        # Its own approval builds it.
        preview = self.preview(decisions=decisions)
        members = self.members(archive.build_export_archive(
            self.export_request(), package=evidence.PACKAGE_BUSINESS,
            decisions=decisions, approval=self.approval(preview)))
        self.assertNotIn(deselected["archive_path"], members)

    def test_a_missing_file_is_declared_and_the_books_still_export(self):
        target = self.pdfs[self.reserve.pk]
        os.remove(self.source_file(target))
        preview = self.preview()
        missing = next(row for row in preview["evidence"]
                       if row["source_kind"] == "statement_reconciliation_evidence"
                       and row["source_id"] == target.pk)
        self.assertEqual(missing["integrity_status"], evidence.STATUS_MISSING)
        self.assertEqual(missing["withheld_reason"], evidence.REASON_FILE_MISSING)
        self.assertEqual(missing["archive_path"], None)
        self.assertIn(missing["attachment_id"],
                      [row["attachment_id"] for row in preview["integrity_omissions"]])
        built = archive.build_export_archive(
            self.export_request(), package=evidence.PACKAGE_BUSINESS,
            decisions=None, approval=self.approval(preview))
        members = self.members(built)
        row = next(item for item in self.evidence_rows(members)
                   if item["source_id"] == str(target.pk))
        self.assertEqual(row["integrity_status"], evidence.STATUS_MISSING)
        self.assertIn("missing", row["reason_text"])
        self.assertIn(missing["attachment_id"],
                      [row["attachment_id"] for row in built["manifest"]["omissions"]])
        # The manifest declares every omission — privacy withholdings, the
        # owner's own deselections and integrity findings — but only the
        # integrity findings are the ones the acknowledgement is about.
        declared_integrity = [row for row in built["manifest"]["omissions"]
                              if row["integrity_status"] != evidence.STATUS_AVAILABLE]
        self.assertEqual([row["attachment_id"] for row in declared_integrity],
                         [row["attachment_id"] for row in preview["integrity_omissions"]])
        unresolved = self.rows(members["unresolved_items.csv"])
        self.assertTrue(any(row["item_kind"] == "source_file_missing"
                            and row["reference_id"] == missing["attachment_id"]
                            for row in unresolved))

    def test_an_approval_must_name_a_selection_digest(self):
        preview = self.preview()
        with self.assertRaises(archive.ExportArchiveInputError):
            archive.build_export_archive(
                self.export_request(), package=evidence.PACKAGE_BUSINESS,
                decisions=None, approval={"approved_by": "synthetic owner"})
        with self.assertRaises(archive.ExportApprovalError):
            archive.build_export_archive(
                self.export_request(), package=evidence.PACKAGE_BUSINESS,
                decisions=None,
                approval=self.approval({**preview, "selection_digest": "0" * 64}))

    def test_two_builds_over_unchanged_books_are_byte_identical(self):
        preview = self.preview()
        approval = self.approval(preview)
        first = archive.build_export_archive(
            self.export_request(), package=evidence.PACKAGE_BUSINESS,
            decisions=None, approval=approval)
        second = archive.build_export_archive(
            self.export_request(), package=evidence.PACKAGE_BUSINESS,
            decisions=None, approval=approval)
        self.assertEqual(first["bytes"], second["bytes"])
        self.assertEqual(first["selection_digest"], second["selection_digest"])
        self.assertEqual(first["manifest"], second["manifest"])
        # The manifest's own hashes prove they match the bytes in the ZIP.
        members = self.members(first)
        for entry in first["manifest"]["files"]:
            self.assertIn(entry["path"], members)
            self.assertEqual(hashlib.sha256(members[entry["path"]]).hexdigest(),
                             entry["sha256"])
            self.assertEqual(len(members[entry["path"]]), entry["bytes"])
        self.assertEqual(first["manifest"]["digests"]["selection_digest"],
                         preview["selection_digest"])

    def test_the_archive_carries_the_approval_it_was_bound_to(self):
        preview = self.preview()
        built = archive.build_export_archive(
            self.export_request(), package=evidence.PACKAGE_BUSINESS,
            decisions=None, approval=self.approval(preview))
        approval = built["manifest"]["approval"]
        self.assertEqual(approval["approved_selection_digest"],
                         preview["selection_digest"])
        self.assertEqual(approval["approved_by"], "synthetic owner")
        self.assertTrue(approval["omissions_acknowledged"])
        self.assertEqual(approval["included_attachment_count"],
                         len(preview["included_attachments"]))
        unsound = [row for row in approval["attachment_decisions"]
                   if row["integrity_status"] != evidence.STATUS_AVAILABLE]
        self.assertEqual(len(unsound), len(preview["integrity_omissions"]))


# ---------------------------------------------------------------------------
# Path and byte safety.
# ---------------------------------------------------------------------------


class ArchiveSafetyTests(ExportBookTestBase):
    def test_member_names_are_plain_relative_paths(self):
        members = self.members(self.download())
        self.assertIn("manifest.json", members)
        self.assertIn("README.md", members)
        for name in members:
            self.assertNotIn("\\", name)
            self.assertFalse(name.startswith("/"))
            self.assertNotIn("..", name.split("/"))
            self.assertNotIn("", name.split("/"))
            self.assertFalse(len(name) > 2 and name[1] == ":")
            self.assertTrue(all(ord(char) >= 32 for char in name))
        self.assertTrue(self.source_members(members))
        self.assertTrue(all(name.startswith("source-evidence/")
                            for name in self.source_members(members)))
        self.assertEqual(len(set(members)), len(members))

    def test_a_recorded_location_outside_protected_storage_is_refused_and_declared(self):
        pdf = InvoicePDF.objects.filter(invoice=self.invoice).first()
        self.assertIsNotNone(pdf)
        outside = os.path.join(os.path.dirname(str(settings.DATA_DIR)),
                               "synthetic-outside.pdf")
        pdf.storage_path = outside
        pdf.save(update_fields=["storage_path"])
        preview = self.preview()
        row = next(item for item in preview["evidence"]
                   if item["kind"] == evidence.KIND_INVOICE_PDF)
        self.assertEqual(row["integrity_status"], evidence.STATUS_UNSAFE_PATH)
        self.assertEqual(row["withheld_reason"], evidence.REASON_PATH_UNSAFE)
        self.assertEqual(row["include"], False)
        self.assertIn("protected storage", row["reason_text"])
        built = archive.build_export_archive(
            self.export_request(), package=evidence.PACKAGE_BUSINESS,
            decisions=None, approval=self.approval(preview))
        members = self.members(built)
        self.assertNotIn("synthetic-outside.pdf",
                         "\n".join(self.source_members(members)))
        self.assertFalse(os.path.exists(outside))

    def test_a_traversal_in_a_stored_name_never_becomes_an_archive_path(self):
        capture = self.charge(self.bank, 1200, on=MAY_START)
        receipt = upload_capture_receipt(
            capture, b"%PDF-1.4 synthetic odd name\n%%EOF\n",
            "odd name.pdf", "application/pdf")
        # A hostile *recorded* name: what an older record or a corrupted row can
        # hold. The bytes stay where they were stored; only the recorded name is
        # hostile, and the archive member name must not inherit it.
        receipt.filename = "..\\..\\evil name.pdf"
        receipt.save(update_fields=["filename"])
        preview = self.preview()
        row = next(item for item in preview["evidence"]
                   if item["source_id"] == receipt.pk)
        self.assertTrue(row["archive_path"].startswith("source-evidence/"))
        self.assertNotIn("..", row["archive_path"].split("/"))
        self.assertNotIn("\\", row["archive_path"])
        self.assertNotIn("\n", row["archive_path"])
        self.assertNotIn(":", row["archive_path"])
        self.assertTrue(all(ord(char) >= 32 for char in row["archive_path"]))
        members = self.members(self.download())
        self.assertIn(row["archive_path"], members)
        self.assertEqual(hashlib.sha256(members[row["archive_path"]]).hexdigest(),
                         receipt.sha256_hex)

    def test_the_zip_writer_refuses_an_unsafe_member_name(self):
        stamp = "2026-06-01T12:00:00+00:00"
        for name in ("../escape.csv", "/absolute.csv", "C:\\books.csv",
                     "a/../../b.csv", "a//b.csv", "", "a/b\x01c.csv",
                     "./same.csv"):
            with self.assertRaises(archive.ExportArchiveError, msg=name):
                archive._zip_bytes([(name, b"x")], stamp)
        with self.assertRaises(archive.ExportArchiveError):
            archive._zip_bytes([("same.csv", b"x"), ("same.csv", b"y")], stamp)

    def test_money_is_integer_cents_and_no_cell_is_a_float(self):
        members = self.members(self.download())
        self.assertNotIn("E-", self.all_business_text(members))
        for name, payload in members.items():
            if not name.endswith(".csv"):
                continue
            for row in self.rows(payload):
                for column, value in row.items():
                    if column.endswith("_cents"):
                        self.assertRegex(
                            value or "0", r"^-?\d+$",
                            msg=f"{name}:{column}={value!r}")
        self.assertIn("integer minor unit", members["README.md"].decode("utf-8"))

    def test_every_csv_has_a_header_and_crlf_line_endings(self):
        members = self.members(self.download())
        for name, payload in members.items():
            if not name.endswith(".csv") or name.startswith("source-evidence/"):
                continue  # a preserved source file travels as its own bytes
            self.assertFalse(payload.startswith(b"\xef\xbb\xbf"), name)
            self.assertIn(b"\r\n", payload, name)
            self.assertTrue(payload.endswith(b"\r\n"), name)
            lines = payload.decode("utf-8").split("\r\n")[:-1]
            self.assertTrue(lines[0], name)
            self.assertEqual(len(self.rows(payload)), len(lines) - 1, name)


# ---------------------------------------------------------------------------
# Read-only: the export is a copy of recorded facts, never an action.
# ---------------------------------------------------------------------------


class ReadOnlyExportTests(ExportBookTestBase):
    def snapshot(self) -> dict:
        files: dict = {}
        for root, _dirs, names in os.walk(str(settings.DATA_DIR)):
            for name in names:
                path = os.path.join(root, name)
                with open(path, "rb") as stream:
                    files[os.path.relpath(path, str(settings.DATA_DIR))] = (
                        hashlib.sha256(stream.read()).hexdigest(),
                        os.path.getsize(path))
        return {"files": files, "stored": _stored_files(),
                "counts": self.ledger_counts()}

    def test_preview_and_download_change_no_record_and_write_no_file(self):
        before = self.snapshot()
        preview = self.preview()
        built = self.download()
        self.assertTrue(built["bytes"])
        after = self.snapshot()
        self.assertEqual(before["files"], after["files"])
        self.assertEqual(before["stored"], after["stored"])
        self.assertEqual(before["counts"], after["counts"])
        # The preview's own claims say so, and the manifest repeats them.
        self.assertIn("posts", preview["claims"]["archive_is_a_copy_of_recorded_facts"])
        self.assertIn("read-only", built["manifest"]["claims"]["archive_is_a_copy_of_recorded_facts"]
                      + built["manifest"]["coverage"]["source_files_note"])
        self.assertTrue(built["manifest"]["coverage"]["source_files_reverified"])

    def test_the_archive_is_a_copy_of_the_books_not_a_second_posting(self):
        # Importing both the invoice and its receipt posting would count the
        # same money twice; the archive says so instead of deciding for a tool.
        built = self.download()
        manifest = built["manifest"]
        readme = self.members(built)["README.md"].decode("utf-8")
        self.assertIn("twice", manifest["not_included"]["target_adapter_files"] + readme)
        self.assertIn("adapter", manifest["not_included"]["target_adapter_files"])
        self.assertIn("tax advice", manifest["not_included"]["tax_advice"])
        # The receipt posts once, and the export names that one posting.
        postings = self.rows(self.members(built)["posting_lineage.csv"])
        receipt_postings = [row for row in postings
                            if any(ref.get("kind") == "m3_receipt"
                                   for ref in json.loads(row["source_refs"]))]
        self.assertTrue(receipt_postings)
        self.assertEqual(len({row["event_key"] for row in receipt_postings}),
                         len(receipt_postings))


# ---------------------------------------------------------------------------
# The authenticated pages.
# ---------------------------------------------------------------------------


class ExportPageTests(ExportBookTestBase):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(username="synthetic-owner",
                                             password="synthetic-password")
        self.client.force_login(self.owner)

    def token_from(self, response) -> str:
        match = re.search(r'name="token" value="([^"]+)"', response.content.decode())
        self.assertIsNotNone(match, "the preview page must carry its signed approval")
        return match.group(1)

    def test_pages_are_login_gated_and_the_preview_is_get_only(self):
        self.client.logout()
        response = self.client.get("/export/archive/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])
        self.assertEqual(self.client.post("/export/archive/download/", {}).status_code, 302)
        self.assertEqual(self.client.post("/export/archive/preview/", {}).status_code, 302)
        self.client.force_login(self.owner)
        response = self.client.get("/export/archive/?start=2026-04-01&end=2026-05-31")
        self.assertEqual(response.status_code, 200)
        self.assertIn("preview", response.content.decode().lower())
        self.assertEqual(self.client.get("/export/archive/preview/").status_code, 405)
        self.assertEqual(self.client.get("/export/archive/download/").status_code, 405)

    def test_the_preview_page_shows_the_exact_selection_and_its_digest(self):
        response = self.client.get("/export/archive/?" + APRIL_MAY_QUERY)
        body = response.content.decode()
        # The page's own digest, read from the page: the view builds its own
        # request, and the generation instant is part of what the digest covers.
        match = re.search(r"Selection digest: <code>([0-9a-f]{64})</code>", body)
        self.assertIsNotNone(match, "the page must show the digest it signs")
        preview = self.preview()
        self.assertEqual(len(match.group(1)), 64)
        self.assertNotEqual(preview["selection_digest"], match.group(1),
                            "a second preview is its own approval, not this one")
        for row in preview["evidence"]:
            self.assertIn(row["attachment_id"], body)
        self.assertIn("journal_lines.csv", body)
        self.assertIn("evidence_manifest.csv", body)
        # A personal statement is named as withheld, with its reason.
        withheld = next(row for row in preview["evidence"]
                        if row["account_ownership"] == "personal")
        self.assertIn(withheld["reason_text"], body)
        self.assertIn("not available to include", body)

    def test_the_preview_page_never_prints_a_personal_file_name(self):
        """The owner sees that a personal file exists and is withheld, and sees
        why — without the page printing the personal register's own file name."""
        body = self.client.get("/export/archive/?" + APRIL_MAY_QUERY).content.decode()
        self.assertIn("name withheld", body)
        for name in self.personal_document_names():
            self.assertNotIn(name, body)
        # The opt-in personal package's own preview does print them: that page is
        # the owner choosing to look at their own registers.
        personal_body = self.client.get(
            "/export/archive/?" + APRIL_MAY_QUERY + "&package=personal").content.decode()
        for name in self.personal_document_names():
            self.assertIn(name, personal_body)

    def test_the_download_produces_the_approved_bytes_and_names_its_digest(self):
        preview_response = self.client.get("/export/archive/?" + APRIL_MAY_QUERY)
        token = self.token_from(preview_response)
        response = self.client.post("/export/archive/download/", {
            "package": "business", "start": APRIL_START.isoformat(),
            "end": MAY_END.isoformat(), "token": token,
            "acknowledge_omissions": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        self.assertIn("attachment", response["Content-Disposition"])
        digest = response["X-Export-Selection-Digest"]
        self.assertEqual(len(digest), 64)
        body = b"".join(response.streaming_content)
        with zipfile.ZipFile(io.BytesIO(body)) as archive_file:
            self.assertIn("manifest.json", archive_file.namelist())
            manifest = archive_file.read("manifest.json").decode("utf-8")
        self.assertIn(digest, manifest)
        self.assertIn("synthetic-owner", manifest)

    def test_a_disclosed_missing_file_requires_an_acknowledgement(self):
        target = self.pdfs[self.reserve.pk]
        os.remove(os.path.join(str(settings.DATA_DIR),
                               evidence_store.STORAGE_DIR_NAME, target.storage_key))
        preview_response = self.client.get("/export/archive/?" + APRIL_MAY_QUERY)
        body = preview_response.content.decode()
        self.assertIn("missing from protected storage", body)
        token = self.token_from(preview_response)
        refused = self.client.post("/export/archive/download/", {
            "package": "business", "start": APRIL_START.isoformat(),
            "end": MAY_END.isoformat(), "token": token})
        self.assertNotEqual(refused.get("Content-Type"), "application/zip")
        self.assertIn("acknowledge", refused.content.decode().lower())
        counts = self.ledger_counts()
        accepted = self.client.post("/export/archive/download/", {
            "package": "business", "start": APRIL_START.isoformat(),
            "end": MAY_END.isoformat(), "token": token,
            "acknowledge_omissions": "1"})
        self.assertEqual(accepted["Content-Type"], "application/zip")
        self.assertEqual(counts, self.ledger_counts())

    def test_a_forged_or_foreign_or_scope_mismatched_token_is_refused(self):
        preview_response = self.client.get("/export/archive/?" + APRIL_MAY_QUERY)
        token = self.token_from(preview_response)
        other = User.objects.create_user(username="other-owner",
                                         password="synthetic-password")
        self.client.force_login(other)
        refused = self.client.post("/export/archive/download/", {
            "package": "business", "start": APRIL_START.isoformat(),
            "end": MAY_END.isoformat(), "token": token,
            "acknowledge_omissions": "1"})
        self.assertNotEqual(refused.get("Content-Type"), "application/zip")
        self.assertIn("not valid", refused.content.decode())
        self.client.force_login(self.owner)
        for payload in ({"token": token + "x"}, {"token": ""},
                        {"token": token, "package": "personal"}):
            fields = {"package": "business", "start": APRIL_START.isoformat(),
                      "end": MAY_END.isoformat(), "acknowledge_omissions": "1"}
            fields.update(payload)
            response = self.client.post("/export/archive/download/", fields)
            self.assertNotEqual(response.get("Content-Type"), "application/zip",
                                payload)
            self.assertIn("preview again", response.content.decode().lower())
        # A different window than the approved one is refused too.
        response = self.client.post("/export/archive/download/", {
            "package": "business", "start": MAY_START.isoformat(),
            "end": MAY_END.isoformat(), "token": token,
            "acknowledge_omissions": "1"})
        self.assertNotEqual(response.get("Content-Type"), "application/zip")
        self.assertIn("different date range", response.content.decode())

    def test_a_change_between_preview_and_download_refuses_the_download(self):
        preview_response = self.client.get("/export/archive/?" + APRIL_MAY_QUERY)
        token = self.token_from(preview_response)
        self.receipt(self.bank, 4200, received_on=MAY_END)
        response = self.client.post("/export/archive/download/", {
            "package": "business", "start": APRIL_START.isoformat(),
            "end": MAY_END.isoformat(), "token": token,
            "acknowledge_omissions": "1"})
        self.assertNotEqual(response.get("Content-Type"), "application/zip")
        self.assertIn("preview again", response.content.decode().lower())

    def test_deselecting_on_the_page_repreviews_and_binds_a_new_approval(self):
        preview_response = self.client.get("/export/archive/?" + APRIL_MAY_QUERY)
        preview = self.preview()
        invoice_pdf = next(row for row in preview["evidence"]
                           if row["kind"] == evidence.KIND_INVOICE_PDF)
        old_token = self.token_from(preview_response)
        repreview = self.client.post("/export/archive/preview/", {
            "package": "business", "start": APRIL_START.isoformat(),
            "end": MAY_END.isoformat(), "token": old_token,
            f"attachment-{invoice_pdf['attachment_id']}": "exclude"})
        self.assertEqual(repreview.status_code, 200)
        new_token = self.token_from(repreview)
        self.assertNotEqual(new_token, old_token)
        self.assertNotIn(invoice_pdf["archive_path"], repreview.content.decode())
        response = self.client.post("/export/archive/download/", {
            "package": "business", "start": APRIL_START.isoformat(),
            "end": MAY_END.isoformat(), "token": new_token,
            "acknowledge_omissions": "1",
            f"attachment-{invoice_pdf['attachment_id']}": "exclude"})
        self.assertEqual(response["Content-Type"], "application/zip")
        body = b"".join(response.streaming_content)
        with zipfile.ZipFile(io.BytesIO(body)) as archive_file:
            self.assertNotIn(invoice_pdf["archive_path"], archive_file.namelist())
        # The same download with the *old* approval is refused.
        stale = self.client.post("/export/archive/download/", {
            "package": "business", "start": APRIL_START.isoformat(),
            "end": MAY_END.isoformat(), "token": old_token,
            "acknowledge_omissions": "1",
            f"attachment-{invoice_pdf['attachment_id']}": "exclude"})
        self.assertNotEqual(stale.get("Content-Type"), "application/zip")
        self.assertIn("preview again", stale.content.decode().lower())

    def test_forcing_a_withheld_personal_statement_into_the_business_book_is_refused(self):
        preview = self.preview()
        personal = next(row for row in preview["evidence"]
                        if row["account_ownership"] == "personal"
                        and row["kind"] == evidence.KIND_STATEMENT_CSV)
        response = self.client.post("/export/archive/preview/", {
            "package": "business", "start": APRIL_START.isoformat(),
            "end": MAY_END.isoformat(),
            f"attachment-{personal['attachment_id']}": "include"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("cannot be included", response.content.decode())

    def test_the_personal_package_is_only_built_when_the_owner_asks(self):
        response = self.client.get("/export/archive/?package=personal&"
                                   + APRIL_MAY_QUERY)
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("personal_accounts.csv", body)
        self.assertNotIn("journal_lines.csv", body)
        token = self.token_from(response)
        download = self.client.post("/export/archive/download/", {
            "package": "personal", "start": APRIL_START.isoformat(),
            "end": MAY_END.isoformat(), "token": token,
            "acknowledge_omissions": "1"})
        self.assertEqual(download["Content-Type"], "application/zip")
        body = b"".join(download.streaming_content)
        with zipfile.ZipFile(io.BytesIO(body)) as archive_file:
            manifest = archive_file.read("manifest.json").decode("utf-8")
        self.assertIn("personal-register", manifest)
        # An uncontracted package name is refused and reported, never guessed at.
        bad = self.client.get("/export/archive/?package=everything&" + APRIL_MAY_QUERY)
        self.assertEqual(bad.status_code, 200)
        self.assertIn("not contracted", bad.content.decode())
        self.assertNotIn("personal_accounts.csv", bad.content.decode())

    def test_the_page_refuses_a_bad_date_and_builds_nothing(self):
        response = self.client.get("/export/archive/?start=nonsense&end=2026-05-31")
        self.assertIn("not a YYYY-MM-DD", response.content.decode())
        both = self.client.get("/export/archive/?start=2026-04-01&as_of=2026-05-31")
        self.assertIn("not both", both.content.decode())


# ---------------------------------------------------------------------------
# The accepted evidence default for a wholly business expense on a personal card.
# ---------------------------------------------------------------------------


class BusinessReceiptOnPersonalCardTests(ExportBookTestBase):
    """A wholly business expense (its reviewed split is all business) paid on a
    personal card: its clearly business-only receipt is preselected and carried in
    the business archive, while the full personal-card statement that also records
    the purchase stays withheld and no personal balance travels with the book.

    This is the M7_ROADMAP.md §Resolve acceptance example: "A $60 business expense
    paid on a mixed-use card appears in the business ledger export with its
    owner-funding entry and preselected business receipt if available ... the
    business ZIP contains no full statement, personal-only rows or personal account
    balances." The funding source is what makes a *statement* personal detail; it
    does not by itself make a *receipt* personal detail — the purchase's own
    reviewed purpose does.

    The capture is created inside these tests, not in the shared fixture, so the
    correction is proven against a real business-only receipt on a personal funding
    register without disturbing the other privacy findings."""

    def wholly_business_on_personal_card(self):
        capture = self.charge(
            self.personal_card, BUSINESS_ON_PERSONAL_CENTS,
            on=BUSINESS_ON_PERSONAL_DATE, personal_cents=0)
        receipt = upload_capture_receipt(
            capture, BUSINESS_ON_PERSONAL_RECEIPT_BYTES,
            BUSINESS_ON_PERSONAL_RECEIPT_NAME, "application/pdf")
        return capture, receipt

    def test_the_receipt_is_preselected_in_the_preview(self):
        capture, receipt = self.wholly_business_on_personal_card()
        preview = self.preview()
        rows = {row["attachment_id"]: row for row in preview["evidence"]}
        row = rows[f"{evidence.KIND_EXPENSE_RECEIPT}-{receipt.pk}"]
        # Clearly business-only: preselected, available, carried, not withheld.
        self.assertEqual(row["preselected"], True, row["attachment_id"])
        self.assertEqual(row["include"], True, row["attachment_id"])
        self.assertIsNone(row["withheld_reason"], row["attachment_id"])
        self.assertEqual(row["integrity_status"], evidence.STATUS_AVAILABLE)
        # A personal card funded it, yet the receipt is business evidence.
        self.assertEqual(row["account_ownership"], "personal", row["attachment_id"])
        self.assertEqual(row["scope_group"], "personal_funding", row["attachment_id"])
        # Its identity survives: the name, archive member and locator stay so the
        # download can carry the bytes, and nothing is disclosed as withheld.
        self.assertEqual(row["original_filename"],
                         BUSINESS_ON_PERSONAL_RECEIPT_NAME, row["attachment_id"])
        self.assertTrue(row["archive_path"], row["attachment_id"])
        self.assertTrue(row["locator"], row["attachment_id"])
        self.assertIsNone(row["filename_withheld_reason"], row["attachment_id"])
        self.assertTrue(row["can_deselect"], "a carried receipt may be deselected")
        # The same personal card's full statement is still withheld for privacy.
        statement = next(item for item in preview["evidence"]
                         if item["kind"] == evidence.KIND_STATEMENT_PDF
                         and item["account_id"] == self.personal_card.pk)
        self.assertEqual(statement["include"], False, statement["attachment_id"])
        self.assertEqual(statement["withheld_reason"],
                         evidence.REASON_MIXED_USE_STATEMENT, statement["attachment_id"])
        self.assertIsNone(statement["original_filename"], statement["attachment_id"])

    def test_the_zip_carries_the_receipt_bytes_and_no_personal_statement_or_balance(self):
        capture, receipt = self.wholly_business_on_personal_card()
        preview = self.preview()
        row = next(item for item in preview["evidence"]
                   if item["source_id"] == receipt.pk
                   and item["kind"] == evidence.KIND_EXPENSE_RECEIPT)
        members = self.members(self.download())
        # The ZIP carries the receipt's exact bytes, hashed as the record pinned.
        payload = members[row["archive_path"]]
        self.assertEqual(payload, BUSINESS_ON_PERSONAL_RECEIPT_BYTES)
        self.assertEqual(hashlib.sha256(payload).hexdigest(), receipt.sha256_hex)
        self.assertIn(row["archive_path"], self.source_members(members))
        # The personal card's own statement file is not shipped and never names a
        # member: only its privacy-safe identity link survives.
        statement_name = self.pdfs[self.personal_card.pk].original_filename
        self.assertNotIn(statement_name, "\n".join(self.source_members(members)))
        for name in members:
            self.assertNotIn(statement_name, name, name)
        # No personal account balance travels in the business book.
        for account_row in self.rows(members["tracked_accounts.csv"]):
            if account_row["ownership"] == "personal":
                self.assertEqual(account_row["opening_balance_cents"], "",
                                 account_row["account_id"])
        # The owner-funding entry is in the ledger: the expense and its 3100 side.
        lines = self.rows(members["journal_lines.csv"])
        codes = {line["code"] for line in lines
                 if line["event_key"] == f"evt-expense-{capture.pk}"}
        self.assertIn("5000", codes)
        self.assertIn("3100", codes)

    def test_the_business_receipt_is_not_duplicated_and_other_withholdings_stay(self):
        capture, receipt = self.wholly_business_on_personal_card()
        business = self.evidence_rows(self.members(self.download()))
        by_id = {row["attachment_id"]: row for row in business}
        receipt_row = by_id[f"{evidence.KIND_EXPENSE_RECEIPT}-{receipt.pk}"]
        self.assertEqual(receipt_row["included"], "true", receipt_row["attachment_id"])
        # A wholly business receipt the business archive carries is not repeated in
        # the opt-in personal package.
        personal = self.evidence_rows(
            self.members(self.download(package=evidence.PACKAGE_PERSONAL)))
        personal_ids = {row["attachment_id"] for row in personal}
        self.assertNotIn(receipt_row["attachment_id"], personal_ids)
        # The other privacy withholdings are preserved unchanged.
        personal_only = by_id[f"{evidence.KIND_EXPENSE_RECEIPT}-{self.personal_only_receipt.pk}"]
        self.assertEqual(personal_only["included"], "false", personal_only["attachment_id"])
        self.assertEqual(personal_only["withheld_reason"],
                         evidence.REASON_PERSONAL_ONLY_EVIDENCE, personal_only["attachment_id"])
        unreviewed = by_id[f"{evidence.KIND_EXPENSE_RECEIPT}-{self.unreviewed_receipt.pk}"]
        self.assertEqual(unreviewed["included"], "false", unreviewed["attachment_id"])
        self.assertEqual(unreviewed["withheld_reason"], evidence.REASON_UNREVIEWED_CAPTURE)
        for statement in [row for row in business
                          if row["account_ownership"] == "personal"
                          and row["kind"] in (evidence.KIND_STATEMENT_PDF,
                                              evidence.KIND_STATEMENT_CSV)]:
            self.assertEqual(statement["included"], "false", statement["attachment_id"])
            self.assertEqual(statement["withheld_reason"],
                             evidence.REASON_MIXED_USE_STATEMENT, statement["attachment_id"])
            self.assertEqual(statement["original_filename"], "", statement["attachment_id"])

    def test_a_mixed_split_receipt_is_still_withheld_and_carried_by_the_personal_package(self):
        # The preserved half of the boundary: a purchase that carries a personal
        # split is not clearly business-only, so its receipt stays out of the
        # business archive even on a personal card, and travels in the personal
        # package.
        capture = self.charge(
            self.personal_card, MIXED_ON_PERSONAL_CENTS,
            on=MIXED_ON_PERSONAL_DATE,
            personal_cents=MIXED_ON_PERSONAL_PERSONAL_CENTS)
        receipt = upload_capture_receipt(
            capture, MIXED_ON_PERSONAL_RECEIPT_BYTES,
            MIXED_ON_PERSONAL_RECEIPT_NAME, "application/pdf")
        business = self.members(self.download())
        row = next(item for item in self.evidence_rows(business)
                   if item["source_id"] == str(receipt.pk)
                   and item["kind"] == evidence.KIND_EXPENSE_RECEIPT)
        self.assertEqual(row["included"], "false", row["attachment_id"])
        self.assertEqual(row["preselected_by_default"], "false", row["attachment_id"])
        self.assertEqual(row["withheld_reason"],
                         evidence.REASON_RECEIPT_NOT_BUSINESS_ONLY, row["attachment_id"])
        # Withheld for privacy, not because the bytes are wrong.
        self.assertEqual(row["integrity_status"], evidence.STATUS_AVAILABLE)
        # A personal register's own withheld receipt keeps only a privacy-safe
        # reference: name, archive member and storage locator are stripped.
        self.assertEqual(row["original_filename"], "", row["attachment_id"])
        self.assertEqual(row["archive_path"], "", row["attachment_id"])
        self.assertIn("personal detail", row["filename_withheld_reason"],
                      row["attachment_id"])
        self.assertNotIn(row["attachment_id"], self.source_members(business))
        # The opt-in personal package carries it, with its identity intact.
        personal = self.members(self.download(package=evidence.PACKAGE_PERSONAL))
        carried = next(item for item in self.evidence_rows(personal)
                       if item["source_id"] == str(receipt.pk)
                       and item["kind"] == evidence.KIND_EXPENSE_RECEIPT)
        self.assertEqual(carried["included"], "true", carried["attachment_id"])
        self.assertEqual(carried["original_filename"],
                         MIXED_ON_PERSONAL_RECEIPT_NAME, carried["attachment_id"])
        self.assertIn(carried["archive_path"], self.source_members(personal))
        self.assertEqual(personal[carried["archive_path"]],
                         MIXED_ON_PERSONAL_RECEIPT_BYTES)


# ---------------------------------------------------------------------------
# The M7-004 privacy-review fix: a withheld personal file's private fingerprint
# (hash) and byte count are redacted from the business preview and every ZIP
# member, on a business or a personal funding register alike, while a clearly
# business-only receipt keeps its fingerprint even when a personal card paid for
# it. The withheld bytes stay bound to the approval through a keyed aggregate.
# ---------------------------------------------------------------------------


class PersonalDetailRedactionPredicateTests(SimpleTestCase):
    """The rule that decides which business-package candidates lose their file
    identity and fingerprint. It is the evidence's own nature, not the funding
    account, that makes a withheld candidate personal detail."""

    def _row(self, *, preselected, reason, ownership):
        return {"preselected": preselected, "withheld_reason": reason,
                "account_ownership": ownership}

    def test_wholly_business_receipts_are_never_redacted_on_either_funding(self):
        for ownership in ("business", "personal"):
            self.assertFalse(
                evidence._is_personal_detail_candidate(
                    self._row(preselected=True, reason=None, ownership=ownership)),
                f"a carried business receipt on a {ownership} register is not personal detail")

    def test_personal_only_and_mixed_are_redacted_regardless_of_funding(self):
        for reason in (evidence.REASON_PERSONAL_ONLY_EVIDENCE,
                       evidence.REASON_RECEIPT_NOT_BUSINESS_ONLY,
                       evidence.REASON_MIXED_USE_STATEMENT):
            for ownership in ("business", "personal"):
                self.assertTrue(
                    evidence._is_personal_detail_candidate(
                        self._row(preselected=False, reason=reason, ownership=ownership)),
                    f"{reason} on a {ownership} register must be redacted")

    def test_unreviewed_capture_is_personal_only_on_a_personal_register(self):
        self.assertTrue(evidence._is_personal_detail_candidate(
            self._row(preselected=False, reason=evidence.REASON_UNREVIEWED_CAPTURE,
                      ownership="personal")))
        self.assertFalse(evidence._is_personal_detail_candidate(
            self._row(preselected=False, reason=evidence.REASON_UNREVIEWED_CAPTURE,
                      ownership="business")))

    def test_owner_deselected_business_receipt_is_not_redacted(self):
        # At the redaction boundary an owner-deselected business attachment has no
        # privacy reason yet (the deselection is applied after this predicate).
        self.assertFalse(evidence._is_personal_detail_candidate(
            self._row(preselected=False, reason=None, ownership="business")))

    def test_business_integrity_deficiency_is_not_personal_detail(self):
        self.assertFalse(evidence._is_personal_detail_candidate(
            self._row(preselected=True, reason=evidence.REASON_FILE_MISSING,
                      ownership="business")))


class WithheldPersonalFingerprintTests(ExportBookTestBase):
    """A withheld personal statement or receipt carries no private fingerprint or
    byte count in the business preview or any ZIP member — including a personal-only
    or mixed receipt funded on a business register — while the wholly business
    receipt a personal card paid for keeps its fingerprint and is carried."""

    def personal_only_with_receipt(self):
        capture = self.personal_only_charge(
            self.personal_card, 2400, on=FP_PERSONAL_ONLY_DATE)
        receipt = upload_capture_receipt(
            capture, FP_PERSONAL_ONLY_BYTES, FP_PERSONAL_ONLY_NAME, "application/pdf")
        return capture, receipt

    def mixed_with_receipt(self, account, cents, personal, on, name, payload):
        capture = self.charge(account, cents, on=on, personal_cents=personal)
        receipt = upload_capture_receipt(capture, payload, name, "application/pdf")
        return capture, receipt

    def wholly_business_on_personal_with_receipt(self):
        capture = self.charge(self.personal_card, 7000,
                              on=FP_BUSINESS_PERSONAL_DATE, personal_cents=0)
        receipt = upload_capture_receipt(
            capture, FP_BUSINESS_PERSONAL_BYTES, FP_BUSINESS_PERSONAL_NAME,
            "application/pdf")
        return capture, receipt

    def preview_row(self, preview, receipt):
        return next(row for row in preview["evidence"] if row["source_id"] == receipt.pk)

    def manifest_row(self, members, receipt):
        return next(row for row in self.evidence_rows(members)
                    if row["source_id"] == str(receipt.pk))

    def test_withheld_personal_receipt_fingerprint_is_absent_on_either_funding(self):
        _po_cap, po = self.personal_only_with_receipt()
        _mp_cap, mp = self.mixed_with_receipt(
            self.personal_card, 9000, 3000, FP_MIXED_PERSONAL_DATE,
            FP_MIXED_PERSONAL_NAME, FP_MIXED_PERSONAL_BYTES)
        _mb_cap, mb = self.mixed_with_receipt(
            self.card, 8000, 3000, FP_MIXED_BUSINESS_DATE,
            FP_MIXED_BUSINESS_NAME, FP_MIXED_BUSINESS_BYTES)
        preview = self.preview()
        members = self.members(self.download())
        preview_json = json.dumps(preview, sort_keys=True, default=str)
        business_text = self.all_business_text(members)
        cases = (
            (po, FP_PERSONAL_ONLY_BYTES, evidence.REASON_PERSONAL_ONLY_EVIDENCE),
            (mp, FP_MIXED_PERSONAL_BYTES, evidence.REASON_RECEIPT_NOT_BUSINESS_ONLY),
            (mb, FP_MIXED_BUSINESS_BYTES, evidence.REASON_RECEIPT_NOT_BUSINESS_ONLY),
        )
        for receipt, payload, reason in cases:
            digest = hashlib.sha256(payload).hexdigest()
            prow = self.preview_row(preview, receipt)
            mrow = self.manifest_row(members, receipt)
            # Withheld and never carried.
            self.assertFalse(prow["include"], receipt.pk)
            self.assertEqual(mrow["included"], "false", receipt.pk)
            self.assertNotIn(mrow["attachment_id"], self.source_members(members),
                             receipt.pk)
            # File identity withheld.
            self.assertIsNone(prow["original_filename"], receipt.pk)
            self.assertEqual(mrow["original_filename"], "", receipt.pk)
            self.assertEqual(mrow["archive_path"], "", receipt.pk)
            self.assertIn("personal detail", mrow["filename_withheld_reason"],
                          receipt.pk)
            # Private fingerprint and byte count redacted from the preview row...
            self.assertIsNone(prow["recorded_sha256"], receipt.pk)
            self.assertIsNone(prow["observed_sha256"], receipt.pk)
            self.assertIsNone(prow["recorded_bytes"], receipt.pk)
            self.assertIsNone(prow["observed_bytes"], receipt.pk)
            # ...and from the ZIP's evidence_manifest.csv columns.
            self.assertEqual(mrow["recorded_sha256"], "", receipt.pk)
            self.assertEqual(mrow["observed_sha256"], "", receipt.pk)
            self.assertEqual(mrow["recorded_bytes"], "", receipt.pk)
            self.assertEqual(mrow["observed_bytes"], "", receipt.pk)
            self.assertEqual(mrow["integrity_detail"], "", receipt.pk)
            # Availability and the omission reason stay.
            self.assertEqual(mrow["integrity_status"], evidence.STATUS_AVAILABLE,
                             receipt.pk)
            self.assertEqual(mrow["withheld_reason"], reason, receipt.pk)
            self.assertTrue(mrow["reason_text"], receipt.pk)
            # The distinctive fingerprint appears nowhere in the business package.
            self.assertNotIn(digest, business_text,
                             f"{receipt.pk} fingerprint leaked into a ZIP member")
            self.assertNotIn(digest, preview_json,
                             f"{receipt.pk} fingerprint leaked into the preview")

    def test_wholly_business_receipt_paid_personally_keeps_its_fingerprint(self):
        _capture, receipt = self.wholly_business_on_personal_with_receipt()
        digest = hashlib.sha256(FP_BUSINESS_PERSONAL_BYTES).hexdigest()
        preview = self.preview()
        built = self.download()
        members = self.members(built)
        prow = self.preview_row(preview, receipt)
        mrow = self.manifest_row(members, receipt)
        # Clearly business-only on a personal register: carried, full identity.
        self.assertTrue(prow["preselected"], receipt.pk)
        self.assertTrue(prow["include"], receipt.pk)
        self.assertEqual(mrow["included"], "true", receipt.pk)
        self.assertEqual(prow["recorded_sha256"], digest, receipt.pk)
        self.assertEqual(prow["observed_sha256"], digest, receipt.pk)
        self.assertEqual(prow["recorded_bytes"], len(FP_BUSINESS_PERSONAL_BYTES),
                         receipt.pk)
        self.assertEqual(mrow["recorded_sha256"], digest, receipt.pk)
        self.assertEqual(mrow["observed_bytes"], str(len(FP_BUSINESS_PERSONAL_BYTES)),
                         receipt.pk)
        self.assertEqual(mrow["integrity_detail"], "", receipt.pk)
        self.assertEqual(prow["original_filename"], FP_BUSINESS_PERSONAL_NAME, receipt.pk)
        # Its bytes really travel in the ZIP, hashed as the record pinned.
        self.assertIn(mrow["archive_path"], self.source_members(members), receipt.pk)
        shipped = members[mrow["archive_path"]]
        self.assertEqual(shipped, FP_BUSINESS_PERSONAL_BYTES)
        self.assertEqual(hashlib.sha256(shipped).hexdigest(), digest)
        # The fingerprint legitimately appears in the business package now.
        self.assertIn(digest, self.all_business_text(members), receipt.pk)

    def test_withheld_personal_fingerprint_is_carried_in_the_personal_package(self):
        _po_cap, po = self.personal_only_with_receipt()
        _mp_cap, mp = self.mixed_with_receipt(
            self.personal_card, 9000, 3000, FP_MIXED_PERSONAL_DATE,
            FP_MIXED_PERSONAL_NAME, FP_MIXED_PERSONAL_BYTES)
        _mb_cap, mb = self.mixed_with_receipt(
            self.card, 8000, 3000, FP_MIXED_BUSINESS_DATE,
            FP_MIXED_BUSINESS_NAME, FP_MIXED_BUSINESS_BYTES)
        members = self.members(self.download(package=evidence.PACKAGE_PERSONAL))
        for receipt, payload in ((po, FP_PERSONAL_ONLY_BYTES),
                                 (mp, FP_MIXED_PERSONAL_BYTES),
                                 (mb, FP_MIXED_BUSINESS_BYTES)):
            row = self.manifest_row(members, receipt)
            digest = hashlib.sha256(payload).hexdigest()
            self.assertEqual(row["included"], "true", receipt.pk)
            self.assertEqual(row["recorded_sha256"], digest, receipt.pk)
            self.assertEqual(row["observed_sha256"], digest, receipt.pk)
            self.assertEqual(row["recorded_bytes"], str(len(payload)), receipt.pk)
            self.assertEqual(row["observed_bytes"], str(len(payload)), receipt.pk)
            self.assertEqual(row["original_filename"], receipt.filename, receipt.pk)
            self.assertEqual(row["filename_withheld_reason"], "", receipt.pk)
            self.assertIn(row["archive_path"], self.source_members(members), receipt.pk)
            self.assertEqual(members[row["archive_path"]], payload, receipt.pk)

    def test_changing_a_withheld_personal_file_after_preview_invalidates_approval(self):
        _po_cap, po = self.personal_only_with_receipt()
        digest = hashlib.sha256(FP_PERSONAL_ONLY_BYTES).hexdigest()
        preview = self.preview()
        # The raw fingerprint is never in the preview the owner approves...
        self.assertNotIn(digest, json.dumps(preview, sort_keys=True, default=str))
        built = archive.build_export_archive(
            self.export_request(), package=evidence.PACKAGE_BUSINESS,
            decisions=None, approval=self.approval(preview))
        # ...nor in the ZIP it approves, yet the private aggregate binds those bytes.
        self.assertNotIn(digest, self.all_business_text(self.members(built)))
        # Tamper the withheld personal bytes after the preview.
        with open(po.storage_path, "wb") as stream:
            stream.write(FP_PERSONAL_ONLY_BYTES + b" tampered after the preview\n%%EOF\n")
        with self.assertRaises(archive.ExportApprovalError) as refused:
            archive.build_export_archive(
                self.export_request(), package=evidence.PACKAGE_BUSINESS,
                decisions=None, approval=self.approval(preview))
        self.assertIn("preview the export again", str(refused.exception).lower())
        # A fresh preview sees the change; its digest differs and the fingerprint
        # is still not published.
        fresh = self.preview()
        self.assertNotEqual(fresh["selection_digest"], preview["selection_digest"])
        self.assertNotIn(digest, json.dumps(fresh, sort_keys=True, default=str))
        fresh_row = self.preview_row(fresh, po)
        self.assertEqual(fresh_row["integrity_status"], evidence.STATUS_CHANGED)
        self.assertIsNone(fresh_row["observed_sha256"])  # still redacted
        # The fresh approval builds; the tampered bytes are declared, not shipped.
        rebuilt = archive.build_export_archive(
            self.export_request(), package=evidence.PACKAGE_BUSINESS,
            decisions=None, approval=self.approval(fresh))
        members = self.members(rebuilt)
        mrow = self.manifest_row(members, po)
        self.assertEqual(mrow["integrity_status"], evidence.STATUS_CHANGED, mrow["attachment_id"])
        self.assertEqual(mrow["withheld_reason"], evidence.REASON_PERSONAL_ONLY_EVIDENCE,
                         mrow["attachment_id"])
        self.assertEqual(mrow["observed_sha256"], "", mrow["attachment_id"])
        self.assertNotIn(digest, self.all_business_text(members))
        self.assertNotIn(mrow["attachment_id"], self.source_members(members))

    def test_deleting_a_withheld_personal_file_after_preview_invalidates_approval(self):
        _po_cap, po = self.personal_only_with_receipt()
        preview = self.preview()
        approval = self.approval(preview)
        os.remove(po.storage_path)
        with self.assertRaises(archive.ExportApprovalError):
            archive.build_export_archive(
                self.export_request(), package=evidence.PACKAGE_BUSINESS,
                decisions=None, approval=approval)
        fresh = self.preview()
        self.assertNotEqual(fresh["selection_digest"], preview["selection_digest"])
        row = self.preview_row(fresh, po)
        self.assertEqual(row["integrity_status"], evidence.STATUS_MISSING)
        self.assertEqual(row["withheld_reason"], evidence.REASON_PERSONAL_ONLY_EVIDENCE)
        self.assertIsNone(row["observed_sha256"])
