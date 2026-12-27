"""M7-006: integrated report-to-archive parity over the shared synthetic book.

Controlling contracts: ``M7_006_TICKET.md`` (open the ZIP independently, verify
hashes and missing-file declarations, compare app and target trial balances,
repeat exports with stable economic records, exercise privacy, verify the source
books are unchanged, owner walkthrough), ``V1_PORTABILITY.md`` acceptance 2
("Archive totals match the app's trial balance and selected period reports, with
the same coverage/Partial notices"), acceptance 3 ("re-run export without data
changes: economic records and totals are identical; generation metadata may
differ") and acceptance 6 ("open the ZIP without this app; verify the manifest,
hashes, documentation and source evidence links; a missing source file appears
explicitly"), and ``M0_REPORTS.md`` §Common controls (a report and its export
carry the same filters, basis, coverage note and generation time).

What is new here is the *integration*, not a re-run of each slice's own checks.
M7-002 verified the reports against the posted lines, M7-004 verified the archive
against the reports it was built from, and M7-005 verified the adapters against
the archive. This suite reads all three at once on one book that carries the
M7_ROADMAP companion facts — a partially paid invoice with a credit-funded
application, a later payment applied outside the selected window, and an account
with posted activity before the export window — and demands that the report a
page shows, the archive a recipient opens, and an expectation computed by hand
from the fixture's own recorded amounts (M7_ROADMAP: "Calculate expected totals
separately from the report queries") all name the same integer cents.

Boundary and deferrals:
* the GnuCash clean-book import and the target trial-balance, multi-split and
  reversal parity checks were **deferred by the owner on 2026-12-10**. Nothing
  here opens a target application, and no target-import compatibility is claimed;
  the adapter package is verified only as a rendering of the approved archive,
  including its own unverified-import labels. Live QuickBooks Online import
  remains unverified.
* the two deferred M6 gates (guided owner walkthrough demo, private institution
  validation) remain open obligations; nothing here claims institution
  compatibility.
* the file-backed WAL concurrency proofs already carried by the accepted
  regression (``core.tests_m4_004_correction_race``,
  ``core.tests_m4_005_checkpoint_race``, ``core.tests_m5_005_concurrency``,
  ``core.tests_m7_003.MonthSignoffRaceTests``) are the concurrency evidence for
  this run; no new race framework is built here. The export seam itself writes
  nothing, so its race behaviour is the approval check proven in
  ``core.tests_m7_004.ApprovalBindingTests`` (a book fact that changes after the
  preview refuses the download).

Two application defects this integration found, both fixed and regression-tested
here rather than worked around in a test:
* ``_operational_scope`` re-armed its own fixpoint loop whenever a linked record
  was already collected, so a window starting after an allocated work week
  exported forever. Growth is now recorded only when a scope collection actually
  gained a key (``ScopeClosureTests``).
* the archive's invoice receivable columns read the *current* receivables
  projection, which folded a payment recorded after the window into an earlier
  window's balance and filled an unclassifiable row with today's figures. They
  now reuse the accepted dated reading, ``report_operations.build_receivables_as_of``,
  as of the window's last day, and a gap is a blank cell with its reason named
  (``DatedReceivablesColumnsTests``). The live Receivables screen is unchanged.
"""

from __future__ import annotations

import datetime
import hashlib
import io
import json
import os
import re
import zipfile

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User

from core import export_adapters as adapters
from core import export_archive as archive
from core import export_evidence as evidence
from core import statement_reconciliation_evidence as evidence_store
from core.funds import apply_correction_credit
from core.models import (
    CLIENT_PAYMENT_RECEIVED, ClientPayment, CorrectionCredit, Invoice,
    INVOICE_STATUS_FINALIZED, INVOICE_STATUS_SUBMITTED, INVOICE_STATUS_VOID,
)
from core.payments import apply_payment
from core.report_coverage import report_coverage
from core.report_ledger import (
    cumulative_coverage,
    cash_movement,
    ledger_trial_balance,
    profit_and_loss,
)
from core.report_operations import receivables_aging

from .tests_m7_001 import APRIL_END, APRIL_START, MAY_END, MAY_START
from .tests_m7_002 import (
    APRIL_MAY_NET_EXPENSE,
    APRIL_NET_EXPENSE,
    APRIL_RECEIPTS,
    OPENING_BANK,
    OPENING_CARD,
    bank_code,
    card_code,
)
from .tests_m7_004 import (
    PERSONAL_INSTITUTION,
    PERSONAL_LAST4,
    PERSONAL_ONLY_PURPOSE,
    PERSONAL_ONLY_VENDOR,
    PERSONAL_RECEIPT_NAME,
    PERSONAL_ROW_TEXT,
    APRIL_MAY_QUERY,
)
from .tests_m7_005 import MIXED_BUSINESS_CENTS, MultiSplitAdapterBook

# --- the companion facts this ticket adds to the shared book -------------------
# Pre-window posted activity. The accepted rule refuses an ordinary posting dated
# on or before an account's verified opening checkpoint (it belongs to the
# reviewed backfill path), so this book produces the fact the way the app does:
# it exports a **May** window, and April's already-posted activity is carried in
# the archive's opening band instead of being dropped.
# A partially paid invoice: one ordinary application and one credit-funded
# application, both inside the window.
INVOICE_TOTAL_CENTS = 400000          # 40 confirmed hours at $100.00
PARTIAL_CENTS = 15000
PARTIAL_DATE = datetime.date(2026, 5, 10)
CREDIT_CENTS = 4000
CREDIT_DATE = datetime.date(2026, 5, 15)
# A later payment applied *outside* the selected window: a fact of June that the
# export must retain as a link without counting it as April-May activity.
JUNE_CENTS = 100000
JUNE_DATE = datetime.date(2026, 6, 10)

# --- the expected figures, computed from the fixture's recorded amounts -------
# Income: the single confirmed April client receipt ($250.00). Invoicing posts
# nothing under the cash-basis contract, so the invoice and its applications add
# no revenue.
EXPECTED_INCOME_CENTS = APRIL_RECEIPTS
# Period expense: April's $250.00 card charge plus the $60.00 business part of
# the personal-card charge ($310.00, M7_ROADMAP), the $10.00 increase the
# May-effective re-split adds ($320.00), and the M7-005 mixed-use business card
# charge's $70.00 business part. The card settlement, reserve transfer, owner
# draw/contribution and opening anchors are never expense (rule 3, rule 4).
EXPECTED_PERIOD_EXPENSE_CENTS = APRIL_MAY_NET_EXPENSE + MIXED_BUSINESS_CENTS
# Carried into a May export: April's own walkthrough amounts, unchanged.
EXPECTED_CARRIED_INCOME_CENTS = APRIL_RECEIPTS
EXPECTED_CARRIED_EXPENSE_CENTS = APRIL_NET_EXPENSE
# The May window's own period activity: the $10.00 the May-effective re-split
# adds, plus the May 12 mixed-use charge's $70.00 business part.
EXPECTED_MAY_PERIOD_EXPENSE_CENTS = 1000 + MIXED_BUSINESS_CENTS
# The business card's opening band in an April-May export is its reviewed
# 2026-03-31 anchor and nothing else: no ordinary activity is dated before the
# window in this book.
EXPECTED_CARD_OPENING_CENTS = OPENING_CARD
EXPECTED_APPLIED_CENTS = PARTIAL_CENTS + CREDIT_CENTS
EXPECTED_BALANCE_CENTS = INVOICE_TOTAL_CENTS - EXPECTED_APPLIED_CENTS

CENTS = re.compile(r"^-?\d+$")


# ---------------------------------------------------------------------------
# The integrated book: the accepted M7-005 export/adapter book plus the three
# companion facts the shared acceptance book asks for.
# ---------------------------------------------------------------------------


class IntegratedParityBook(MultiSplitAdapterBook):
    """The shared M7 synthetic book, its multi-split adapter charge, and the
    receivables and pre-window activity an export has to represent honestly."""

    def setUp(self):
        super().setUp()
        # The privacy sentinels have to be real book facts or the claim proves
        # nothing: the personal registers name their institution and card digits
        # the way a real one does (the same staging M7-004 uses).
        for account in (self.personal_card, self.personal_bank):
            account.institution = PERSONAL_INSTITUTION
            account.last4 = PERSONAL_LAST4
            account.save()
        self.partial_payment = self.received_payment(PARTIAL_CENTS, PARTIAL_DATE,
                                                     "synthetic-m7006-partial")
        self.partial_application = apply_payment(
            self.partial_payment,
            [{"invoice": self.invoice, "amount_cents": PARTIAL_CENTS,
              "effective_date": PARTIAL_DATE}], actor="owner")[0]
        self.credit_payment = self.received_payment(CREDIT_CENTS, CREDIT_DATE,
                                                    "synthetic-m7006-credit-source")
        self.correction_credit = CorrectionCredit.objects.create(
            payment=self.credit_payment, amount_cents=CREDIT_CENTS,
            remaining_cents=CREDIT_CENTS)
        self.credit_application = apply_correction_credit(
            self.credit_payment, self.invoice, CREDIT_CENTS, CREDIT_DATE,
            actor="owner", request_id="req-m7006-credit",
            source_credit=self.correction_credit)
        self.june_payment = self.received_payment(JUNE_CENTS, JUNE_DATE,
                                                  "synthetic-m7006-june")
        self.june_application = apply_payment(
            self.june_payment,
            [{"invoice": self.invoice, "amount_cents": JUNE_CENTS,
              "effective_date": JUNE_DATE}], actor="owner")[0]
        # No lifecycle restaging here: ExportBookTestBase pins the finalize clock
        # inside the exported window, so this book's invoice is issued, finalized
        # and submitted on dates that agree with each other and fall inside the
        # window — which is what the dated receivables reading reads. The June
        # application above is deliberately outside it.

    # --- fixture helpers -------------------------------------------------------
    def received_payment(self, cents, on, reference):
        return ClientPayment.objects.create(
            client=self.billing_client, request_id=f"req-{reference}",
            amount_cents=cents, status=CLIENT_PAYMENT_RECEIVED, received_on=on,
            destination_account=self.bank, recorded_by="owner", reference=reference)

    # --- reads shared by the parity tests --------------------------------------
    def reads(self, request=None):
        """Every accepted read a recipient compares the archive against."""
        request = request or self.export_request()
        return {
            "request": request,
            "trial": ledger_trial_balance(request),
            "pnl": profit_and_loss(request),
            "cash": cash_movement(request),
            "coverage": report_coverage(request),
            "cumulative": cumulative_coverage(request),
            "aging": receivables_aging(request),
        }

    def built(self):
        return self.download()

    def snapshot(self) -> dict:
        """Every byte the app owns, hashed, plus a row count of every model:
        the before/after picture a read-only claim is checked against."""
        files: dict = {}
        for root, _dirs, names in os.walk(str(settings.DATA_DIR)):
            for name in names:
                path = os.path.join(root, name)
                with open(path, "rb") as stream:
                    files[os.path.relpath(path, str(settings.DATA_DIR))] = (
                        hashlib.sha256(stream.read()).hexdigest(), os.path.getsize(path))
        models = apps.get_app_config("core").get_models()
        return {"files": files,
                "counts": {model._meta.db_table: model.objects.count() for model in models}}

    # --- clean-room opening: stdlib only, no app code --------------------------
    @staticmethod
    def verify_declared(package_bytes: dict | bytes, *, manifest_name: str = "manifest.json",
                        readme_name: str = "README.md") -> tuple[dict, dict]:
        """Open a produced package the way a recipient does and prove every
        declared hash, byte count and row count against the bytes actually
        inside. Raises on any mismatch."""
        payload = package_bytes["bytes"] if isinstance(package_bytes, dict) else package_bytes
        with zipfile.ZipFile(io.BytesIO(payload)) as bundle:
            names = bundle.namelist()
            members = {name: bundle.read(name) for name in names}
        if len(names) != len(set(names)):
            raise AssertionError(f"the ZIP names a member twice: {names}")
        for name in names:
            parts = name.split("/")
            if (name.startswith("/") or "\\" in name or ".." in parts
                    or "" in parts or name == ""):
                raise AssertionError(f"unsafe member name {name!r}")
        if manifest_name not in members or readme_name not in members:
            raise AssertionError(f"the package carries neither {manifest_name} nor {readme_name}")
        manifest = json.loads(members[manifest_name].decode("utf-8"))
        declared = {entry["path"]: entry for entry in manifest["files"]}
        if len(declared) != len(manifest["files"]):
            raise AssertionError("manifest.json declares one member path twice")
        for path, entry in declared.items():
            if path not in members:
                raise AssertionError(f"manifest declares {path!r}, the ZIP does not contain it")
            body = members[path]
            if hashlib.sha256(body).hexdigest() != entry["sha256"]:
                raise AssertionError(f"{path}: the manifest hash is not the member's hash")
            if len(body) != entry["bytes"]:
                raise AssertionError(f"{path}: the manifest byte count is wrong")
            if entry["rows"] is not None:
                rows = max(body.count(b"\r\n") - 1, 0)
                if rows != entry["rows"]:
                    raise AssertionError(f"{path}: the manifest row count is {entry['rows']}, "
                                         f"the member holds {rows}")
        undeclared = [name for name in members
                      if name not in declared and name not in (manifest_name, readme_name)]
        if undeclared:
            raise AssertionError(f"members are absent from the manifest: {sorted(undeclared)}")
        # Every evidence candidate the manifest names is either in the ZIP or
        # declared as an omission; nothing vanishes silently.
        return members, manifest

    @staticmethod
    def open_clean_room(package_bytes: dict | bytes) -> tuple[dict, dict]:
        """verify_declared plus the archive's own evidence and omission rules."""
        members, manifest = IntegratedParityBook.verify_declared(package_bytes)
        evidence_rows = _rows(members["evidence_manifest.csv"])
        declared = {entry["path"] for entry in manifest["files"]}
        for row in evidence_rows:
            if row["included"] == "true":
                if row["archive_path"] not in members:
                    raise AssertionError(f"{row['attachment_id']} is included but not in the ZIP")
                if (hashlib.sha256(members[row["archive_path"]]).hexdigest()
                        != row["observed_sha256"]):
                    raise AssertionError(f"{row['attachment_id']}: the shipped bytes do not "
                                         "hash the way the manifest says")
                if row["archive_path"] not in declared:
                    raise AssertionError(f"{row['archive_path']} ships without a manifest entry")
            else:
                if row["archive_path"] in members:
                    raise AssertionError(f"{row['attachment_id']} is withheld yet shipped")
                if row["attachment_id"] not in {o["attachment_id"]
                                                for o in manifest["omissions"]}:
                    raise AssertionError(f"{row['attachment_id']} is omitted without being "
                                         "declared in manifest.json")
        for omission in manifest["omissions"]:
            row = next((item for item in evidence_rows
                        if item["attachment_id"] == omission["attachment_id"]), None)
            if row is None:
                raise AssertionError(f"manifest omission {omission['attachment_id']} is not "
                                     "named in evidence_manifest.csv")
            if row["integrity_status"] != omission["integrity_status"]:
                raise AssertionError(f"{omission['attachment_id']}: the manifest and "
                                     "evidence_manifest.csv disagree about integrity")
        return members, manifest


def _rows(payload: bytes) -> list:
    import csv
    return list(csv.DictReader(io.StringIO(payload.decode("utf-8"), newline="")))


# ---------------------------------------------------------------------------
# Report ↔ archive ↔ hand-computed expectation: one set of integer cents.
# ---------------------------------------------------------------------------


class ReportArchiveParityTests(IntegratedParityBook):
    def test_the_archive_journal_matches_the_reports_and_the_hand_computed_totals(self):
        reads = self.reads()
        built = self.built()
        members, manifest = self.open_clean_room(built)
        lines = _rows(members["journal_lines.csv"])
        entries = _rows(members["journal_entries.csv"])
        trial = {row["code"]: row for row in _rows(members["trial_balance.csv"])}
        totals = {row["band"]: row for row in _rows(members["trial_balance_totals.csv"])}

        def net(code: str, band: str) -> int:
            """Debits positive, computed straight from the exported lines."""
            return sum(int(line["amount_cents"]) if line["direction"] == "debit"
                       else -int(line["amount_cents"])
                       for line in lines if line["code"] == code and line["band"] == band)

        income = sum(int(line["amount_cents"]) if line["direction"] == "credit"
                     else -int(line["amount_cents"])
                     for line in lines
                     if line["band"] == "period" and line["category"] == "income")
        expense = sum(int(line["amount_cents"]) if line["direction"] == "debit"
                      else -int(line["amount_cents"])
                      for line in lines
                      if line["band"] == "period" and line["category"] == "expense")
        def band_net(band: str, category: str) -> int:
            signed = 1 if category == "expense" else -1
            return sum(signed * int(line["amount_cents"])
                       if line["direction"] == "debit" else -signed * int(line["amount_cents"])
                       for line in lines
                       if line["band"] == band and line["category"] == category)

        # 1. the hand-computed expectation,
        self.assertEqual(income, EXPECTED_INCOME_CENTS)
        self.assertEqual(expense, EXPECTED_PERIOD_EXPENSE_CENTS)
        # In this window everything carried in is a reviewed opening anchor: no
        # ordinary economic event is dated before 2026-04-01 in this book.
        self.assertEqual(band_net("opening", "expense"), 0)
        self.assertEqual(band_net("opening", "income"), 0)
        opening_entry_ids = {int(row["entry_id"]) for row in entries
                             if row["band"] == "opening"}
        self.assertTrue(opening_entry_ids)
        self.assertTrue(all(row["balance_only"] == "true" for row in entries
                            if row["band"] == "opening"),
                        "this window carries only reviewed opening anchors")
        self.assertTrue(opening_entry_ids
                        <= {int(pk) for pk in manifest["ledger"]["balance_only_entry_ids"]})
        # 2. the accepted reports,
        self.assertEqual(reads["pnl"]["income_total_cents"], income)
        self.assertEqual(reads["pnl"]["expense_total_cents"], expense)
        self.assertEqual(reads["pnl"]["net_income_cents"], income - expense)
        # 3. and the archive the owner downloads, all the same cents.
        self.assertEqual(manifest["ledger"]["journal_debit_cents"],
                         manifest["ledger"]["journal_credit_cents"])
        self.assertEqual(manifest["ledger"]["entry_count"], len(entries))
        self.assertEqual(manifest["ledger"]["line_count"], len(lines))
        for band in ("opening", "period", "ending"):
            report_band = reads["trial"][f"{band}_totals"]
            self.assertEqual(int(totals[band]["debit_cents"]), report_band["debit_cents"], band)
            self.assertEqual(int(totals[band]["credit_cents"]), report_band["credit_cents"], band)
            self.assertEqual(totals[band]["balanced"], "true", band)
            self.assertEqual(manifest["trial_balance_totals"][band], report_band, band)
        # Every account row agrees between the report and the CSV, and each
        # account's own bands add up.
        for row in reads["trial"]["accounts"]:
            exported = trial[row["code"]]
            for band in ("opening", "period", "ending"):
                self.assertEqual(int(exported[f"{band}_debit_cents"]),
                                 row[f"{band}_debit_cents"], row["code"])
                self.assertEqual(int(exported[f"{band}_credit_cents"]),
                                 row[f"{band}_credit_cents"], row["code"])
            self.assertEqual(int(exported["ending_balance_cents"]),
                             int(exported["opening_balance_cents"])
                             + int(exported["movement_balance_cents"]), row["code"])
        self.assertEqual(net(card_code(self), "opening"), -EXPECTED_CARD_OPENING_CENTS)
        self.assertEqual(int(trial[card_code(self)]["opening_balance_cents"]),
                         EXPECTED_CARD_OPENING_CENTS)
        self.assertEqual(int(trial[bank_code(self)]["opening_balance_cents"]), OPENING_BANK)
        # The journal balances entry by entry, in the archive and in the manifest.
        for entry in entries:
            self.assertEqual(entry["balanced"], "true", entry["entry_id"])
            self.assertEqual(entry["debit_total_cents"], entry["credit_total_cents"],
                             entry["entry_id"])
        self.assertTrue(manifest["ledger"]["every_entry_balanced"])
        self.assertEqual(manifest["ledger"]["unbalanced_entry_ids"], [])

    def test_activity_posted_before_the_window_is_carried_into_the_opening_band(self):
        """The companion fact the shared acceptance book asks for: an account with
        posted activity *before* the selected window. The accepted rule refuses an
        ordinary posting dated on or before a verified opening checkpoint, so the
        fact is produced the way the app produces it — by selecting a May window on
        a book that already has April's events posted. They must travel."""
        april_request = self.request(start=APRIL_START, end=APRIL_END)
        may_request = self.request(start=MAY_START, end=MAY_END)
        april_members, april_manifest = self.open_clean_room(self.download(request=april_request))
        may_members, may_manifest = self.open_clean_room(self.download(request=may_request))

        def band_totals(members: dict, band: str) -> dict:
            row = next(row for row in _rows(members["trial_balance_totals.csv"])
                       if row["band"] == band)
            return {key: value for key, value in row.items() if key != "band"}

        # 1. The bands meet exactly: what the April export ends with is what the
        #    May export begins with — in the CSV, in both manifests, and in the
        #    report the owner would see for the May window.
        self.assertEqual(may_manifest["trial_balance_totals"]["opening"],
                         april_manifest["trial_balance_totals"]["ending"])
        self.assertEqual(band_totals(may_members, "opening"),
                         band_totals(april_members, "ending"))
        self.assertEqual(ledger_trial_balance(may_request)["opening_totals"],
                         april_manifest["trial_balance_totals"]["ending"])

        # 2. The carried band is real economic activity, not only the anchors.
        may_entries = _rows(may_members["journal_entries.csv"])
        carried = [row for row in may_entries if row["band"] == "opening"]
        carried_events = {row["entry_id"] for row in carried if row["balance_only"] == "false"}
        self.assertTrue(carried_events, "April's posted events must be carried, not dropped")
        april_period = {row["entry_id"] for row in _rows(april_members["journal_entries.csv"])
                        if row["band"] == "period"}
        self.assertTrue(april_period <= carried_events,
                        "every event the April window posted must appear carried in May")
        for row in carried:
            self.assertLess(row["economic_date"], MAY_START.isoformat(), row["entry_id"])
            self.assertEqual(row["balanced"], "true", row["entry_id"])

        # 3. The carried amounts are April's own walkthrough amounts, and the May
        #    window's own activity is only what May posted.
        may_lines = _rows(may_members["journal_lines.csv"])

        def band_net(band: str, category: str) -> int:
            normal = 1 if category == "expense" else -1
            return sum(normal * int(line["amount_cents"]) if line["direction"] == "debit"
                       else -normal * int(line["amount_cents"])
                       for line in may_lines
                       if line["band"] == band and line["category"] == category)

        self.assertEqual(band_net("opening", "income"), EXPECTED_CARRIED_INCOME_CENTS)
        self.assertEqual(band_net("opening", "expense"), EXPECTED_CARRIED_EXPENSE_CENTS)
        self.assertEqual(band_net("period", "income"), 0)
        self.assertEqual(band_net("period", "expense"), EXPECTED_MAY_PERIOD_EXPENSE_CENTS)
        may_pnl = profit_and_loss(may_request)
        self.assertEqual(may_pnl["income_total_cents"], 0)
        self.assertEqual(may_pnl["expense_total_cents"], EXPECTED_MAY_PERIOD_EXPENSE_CENTS)

        # 4. The invoice issued before the window travels by its links, and the
        #    June application stays a link rather than May activity.
        invoices = {row["invoice_id"]: row for row in _rows(may_members["invoices.csv"])}
        self.assertIn(str(self.invoice.pk), invoices,
                      "a record linked to an in-window application stays resolvable")
        self.assertEqual(invoices[str(self.invoice.pk)]["derived_applied_cents"],
                         str(EXPECTED_APPLIED_CENTS))
        applications = [row for row in _rows(may_members["payment_applications.csv"])
                        if row["invoice_id"] == str(self.invoice.pk)]
        self.assertEqual({row["amount_cents"] for row in applications},
                         {str(PARTIAL_CENTS), str(CREDIT_CENTS), str(JUNE_CENTS)})
        self.assertEqual(sum(int(row["amount_cents"]) for row in applications
                             if MAY_START.isoformat() <= row["effective_date"] <= MAY_END.isoformat()),
                         EXPECTED_APPLIED_CENTS)

    def test_the_archive_matches_the_profit_and_loss_and_cash_movement_reads(self):
        reads = self.reads()
        members, _manifest = self.open_clean_room(self.built())
        lines = _rows(members["journal_lines.csv"])
        trial = {row["code"]: row for row in _rows(members["trial_balance.csv"])}

        # P&L: the same per-account nets the report groups by.
        report_rows = {row["code"]: row["net_cents"]
                       for group in ("income", "expense")
                       for row in reads["pnl"][group]}
        from_archive: dict = {}
        for line in lines:
            if line["band"] != "period" or line["category"] not in ("income", "expense"):
                continue
            signed = int(line["amount_cents"]) * (
                1 if (line["direction"] == "debit") == (line["category"] == "expense")
                else -1)
            from_archive[line["code"]] = from_archive.get(line["code"], 0) + signed
        self.assertEqual(from_archive, report_rows)

        # Cash movement: beginning + movement = ending, on the archive's own
        # trial-balance columns for the same codes.
        for account in reads["cash"]["accounts"]:
            row = trial[account["code"]]
            self.assertEqual(account["beginning_balance_cents"],
                             int(row["opening_balance_cents"]), account["code"])
            self.assertEqual(account["movement_cents"],
                             int(row["movement_balance_cents"]), account["code"])
            self.assertEqual(account["ending_balance_cents"],
                             int(row["ending_balance_cents"]), account["code"])
            self.assertTrue(account["reconciles"], account["code"])
        self.assertEqual(reads["cash"]["total_movement_cents"],
                         sum(int(trial[account["code"]]["movement_balance_cents"])
                             for account in reads["cash"]["accounts"]))

    def test_the_archive_coverage_notices_match_the_report_coverage_reads(self):
        reads = self.reads()
        members, manifest = self.open_clean_room(self.built())
        coverage = reads["coverage"]
        self.assertEqual(coverage["coverage_status"], "partial",
                         "this book has an unreviewed capture and unresolved register rows")
        self.assertEqual(manifest["coverage"]["window_status"], coverage["coverage_status"])
        self.assertEqual(manifest["coverage"]["cumulative_status"],
                         reads["cumulative"]["status"])
        exported = _rows(members["coverage_reasons.csv"])

        def reason_keys(reasons):
            return {(reason["kind"], str(reason["account_id"]) if reason.get("account_id") else "",
                     reason.get("start"), reason.get("end"))
                    for reason in reasons if reason.get("scope_group") != "personal_excluded"}

        def exported_keys(scope: str):
            return {(row["kind"], row["account_id"], row["start"], row["end"])
                    for row in exported if row["coverage_scope"] == scope}

        self.assertEqual(exported_keys("selected_window"),
                         reason_keys(coverage["reasons"]),
                         "the archive must carry the same Partial reasons the report shows")
        self.assertEqual(exported_keys("cumulative_history"),
                         reason_keys(reads["cumulative"]["reasons"]),
                         "the carried-in band's history judgment travels too")
        # The Partial label names accounts and dates, never an institution.
        for row in exported:
            self.assertTrue(row["account_name"], row["kind"])
            self.assertTrue(row["start"] and row["end"], row["kind"])
        self.assertTrue(any(row["item_kind"] == "unreviewed_expense_capture"
                            for row in _rows(members["unresolved_items.csv"])))
        self.assertTrue(any(row["item_kind"] == "unresolved_register_row"
                            for row in _rows(members["unresolved_items.csv"])))

    def test_the_operational_archive_rows_tie_to_the_receivables_aging_read(self):
        reads = self.reads()
        members, _manifest = self.open_clean_room(self.built())
        invoices = {row["invoice_id"]: row for row in _rows(members["invoices.csv"])}
        invoice = invoices[str(self.invoice.pk)]

        # Hand-computed: a $400.00 invoice with a $150.00 payment and a $40.00
        # credit-funded application applied inside the window.
        self.assertEqual(int(invoice["frozen_total_cents"]), INVOICE_TOTAL_CENTS)
        self.assertEqual(int(invoice["derived_applied_cents"]), EXPECTED_APPLIED_CENTS)
        self.assertEqual(int(invoice["derived_balance_cents"]), EXPECTED_BALANCE_CENTS)
        self.assertEqual(invoice["derived_payment_status"], "partially_paid")

        aging_row = next(row for bucket in reads["aging"]["buckets"]
                         for row in bucket["invoices"]
                         if row["invoice_id"] == self.invoice.pk)
        for column, key in (("derived_applied_cents", "applied_cents"),
                            ("derived_balance_cents", "balance_cents"),
                            ("derived_payment_status", "payment_status"),
                            ("derived_aging_bucket", "aging_bucket"),
                            ("derived_days_past_due_as_of_window_end", "days_past_due")):
            self.assertEqual(invoice[column], str(aging_row[key]), column)
        self.assertEqual(aging_row["applications_after_as_of_cents"], JUNE_CENTS,
                         "the June application is a fact of June, disclosed apart")

        applications = [row for row in _rows(members["payment_applications.csv"])
                        if row["invoice_id"] == str(self.invoice.pk)]
        self.assertEqual({row["amount_cents"] for row in applications},
                         {str(PARTIAL_CENTS), str(CREDIT_CENTS), str(JUNE_CENTS)})
        in_window = [row for row in applications
                     if APRIL_START.isoformat() <= row["effective_date"] <= MAY_END.isoformat()]
        self.assertEqual(sum(int(row["amount_cents"]) for row in in_window),
                         EXPECTED_APPLIED_CENTS)
        # The out-of-window link is retained so the record stays resolvable, and
        # it is not counted as in-window activity.
        june = next(row for row in applications if row["effective_date"] == JUNE_DATE.isoformat())
        self.assertEqual(june["amount_cents"], str(JUNE_CENTS))
        self.assertEqual(june["correction_credit_id"], "")
        credit_row = next(row for row in applications
                          if row["effective_date"] == CREDIT_DATE.isoformat())
        self.assertEqual(credit_row["correction_credit_id"], str(self.correction_credit.pk))
        payments = {row["payment_id"] for row in _rows(members["client_payments.csv"])}
        self.assertIn(str(self.june_payment.pk), payments,
                      "an out-of-range payment linked to an in-scope invoice is retained")
        self.assertGreater(JUNE_DATE, datetime.date.fromisoformat(
            reads["request"]["economic_window"]["end"]))


# ---------------------------------------------------------------------------
# The package as a recipient sees it: hashes, declared omissions, repeatability.
# ---------------------------------------------------------------------------


class PackageIntegrityTests(IntegratedParityBook):
    def test_a_clean_room_open_verifies_every_hash_and_declared_omission(self):
        members, manifest = self.open_clean_room(self.built())
        self.assertEqual(manifest["schema_version"], archive.EXPORT_ARCHIVE_VERSION)
        self.assertEqual(manifest["archive_kind"], "business-book")
        self.assertTrue(manifest["coverage"]["source_files_reverified"])
        # A withheld personal statement is declared with its reason, and the
        # included evidence hashes to what the books recorded.
        withheld = [row for row in _rows(members["evidence_manifest.csv"])
                    if row["included"] == "false"]
        self.assertTrue(withheld)
        self.assertTrue(all(row["withheld_reason"] and row["reason_text"]
                            for row in withheld))
        declared_omissions = {row["attachment_id"] for row in manifest["omissions"]}
        self.assertTrue({row["attachment_id"] for row in withheld} <= declared_omissions)
        included = [row for row in _rows(members["evidence_manifest.csv"])
                    if row["included"] == "true"]
        self.assertTrue(included)
        for row in included:
            self.assertEqual(hashlib.sha256(members[row["archive_path"]]).hexdigest(),
                             row["recorded_sha256"], row["original_filename"])
        # The money rule the README states holds in every member.
        self.assertIn("integer minor unit", members["README.md"].decode("utf-8"))
        for name, payload in members.items():
            if not name.endswith(".csv"):
                continue
            for row in _rows(payload):
                for column, value in row.items():
                    if column.endswith("_cents"):
                        self.assertRegex(value or "0", CENTS, msg=f"{name}:{column}")

    def test_a_missing_source_file_is_declared_and_the_rest_still_verifies(self):
        target = self.pdfs[self.reserve.pk]
        baseline = self.open_clean_room(self.built())[1]
        os.remove(os.path.join(str(settings.DATA_DIR),
                               evidence_store.STORAGE_DIR_NAME, target.storage_key))
        members, manifest = self.open_clean_room(self.built())
        missing = next(row for row in _rows(members["evidence_manifest.csv"])
                       if row["source_kind"] == "statement_reconciliation_evidence"
                       and row["source_id"] == str(target.pk))
        self.assertEqual(missing["integrity_status"], evidence.STATUS_MISSING)
        self.assertEqual(missing["withheld_reason"], evidence.REASON_FILE_MISSING)
        self.assertEqual(missing["archive_path"], "")
        self.assertIn(missing["attachment_id"],
                      [row["attachment_id"] for row in manifest["omissions"]])
        self.assertTrue(any(row["item_kind"] == "source_file_missing"
                            and row["reference_id"] == missing["attachment_id"]
                            for row in _rows(members["unresolved_items.csv"])))
        # The omission changes the evidence selection, not the books: the ledger
        # control totals are byte-for-byte the same figures as the complete run.
        self.assertEqual(manifest["trial_balance_totals"], baseline["trial_balance_totals"])
        self.assertEqual(manifest["ledger"]["entry_count"], baseline["ledger"]["entry_count"])
        self.assertEqual(manifest["ledger"]["line_count"], baseline["ledger"]["line_count"])
        self.assertNotIn(f"source-evidence/{missing['attachment_id']}", "\n".join(members))

    def test_repeat_exports_hold_the_economic_records_while_generation_metadata_differs(self):
        request = self.export_request()
        first = self.download(request=request)
        again = self.download(request=request)
        self.assertEqual(first["bytes"], again["bytes"],
                         "the same approved selection over unchanged books is byte-identical")
        self.assertEqual(first["selection_digest"], again["selection_digest"])

        later = self.april_may()  # a fresh generation instant, the same window
        self.assertNotEqual(later["generation_time"], request["generation_time"])
        rebuilt = self.download(request=later)
        first_members, first_manifest = self.open_clean_room(first)
        rebuilt_members, rebuilt_manifest = self.open_clean_room(rebuilt)
        economic_first = {name: payload for name, payload in first_members.items()
                          if name.endswith(".csv") or name.startswith("source-evidence/")}
        economic_rebuilt = {name: payload for name, payload in rebuilt_members.items()
                            if name.endswith(".csv") or name.startswith("source-evidence/")}
        self.assertEqual(economic_first, economic_rebuilt,
                         "V1_PORTABILITY acceptance 3: economic records are identical")
        self.assertEqual(first_manifest["digests"]["records_digest"],
                         rebuilt_manifest["digests"]["records_digest"])
        self.assertEqual(first_manifest["trial_balance_totals"],
                         rebuilt_manifest["trial_balance_totals"])
        # Generation metadata is allowed to differ.
        self.assertNotEqual(first_manifest["generated_at"],
                            rebuilt_manifest["generated_at"])
        self.assertNotEqual(first["selection_digest"], rebuilt["selection_digest"])

    def test_the_integrated_flow_writes_nothing_to_the_books_or_storage(self):
        before = self.snapshot()
        reads = self.reads()
        built = self.download()
        adapters.build_adapter_plan(built)
        package = adapters.build_target_adapters(built)
        self.assertTrue(package["bytes"])
        after = self.snapshot()
        self.assertEqual(before["counts"], after["counts"])
        self.assertEqual(before["files"], after["files"])
        self.assertEqual(self.reads()["trial"]["ending_totals"],
                         reads["trial"]["ending_totals"])

    def test_the_download_names_say_what_the_package_is(self):
        """Owner-facing names, not build markers."""
        built = self.built()
        window = (f"{APRIL_START.isoformat()}-to-{MAY_END.isoformat()}")
        self.assertEqual(built["filename"], f"books-business-archive-{window}.zip")
        package = adapters.build_target_adapters(built)
        self.assertEqual(package["filename"], f"books-target-adapters-{window}.zip")
        # The adapter package names the approved archive it was built from.
        self.assertEqual(package["manifest"]["archive"]["archive_filename"],
                         built["filename"])
        self.assertNotIn("synthetic", built["filename"])
        self.assertNotIn("synthetic", package["filename"])

    def test_the_business_package_carries_no_personal_register_fact(self):
        """The companion facts add no personal leak, and the sentinels are real."""
        members, manifest = self.open_clean_room(self.built())
        text = self.all_business_text(members)
        personal_statement_file = self.pdfs[self.personal_bank.pk].original_filename
        sentinels = {
            "personal-only purchase vendor": PERSONAL_ONLY_VENDOR,
            "personal-only purchase purpose": PERSONAL_ONLY_PURPOSE,
            "personal register row text": PERSONAL_ROW_TEXT,
            "personal institution": PERSONAL_INSTITUTION,
            "personal-only receipt name": PERSONAL_RECEIPT_NAME,
            "personal statement file name": personal_statement_file,
        }
        real = self._real_book_facts()
        for label, value in sentinels.items():
            self.assertIn(value, real, f"{label} is not a real book fact")
            self.assertNotIn(value, text, f"the business package discloses {label}")
        # The card digits are checked cell by cell: four digits are also valid
        # hex, and the manifest is full of digests (the M7-004 discipline).
        self.assertIn(PERSONAL_LAST4, real)
        for name, payload in members.items():
            if not name.endswith(".csv"):
                continue
            for row in _rows(payload):
                if row.get("last4"):
                    self.assertNotEqual(row["last4"], PERSONAL_LAST4, name)
        for row in _rows(members["tracked_accounts.csv"]):
            self.assertEqual(row["institution"], "", row["account_id"])
            self.assertEqual(row["last4"], "", row["account_id"])
        self.assertNotIn("personal", manifest["archive_kind"])

    def _real_book_facts(self) -> str:
        """Each sentinel must exist somewhere in the books, or the privacy claim
        above proves nothing."""
        from core.models import ExpenseCapture, StatementMovement
        from core.models import ExpenseReceiptFile, StatementReconciliationEvidence
        parts = [capture.vendor + " " + capture.business_purpose
                 for capture in ExpenseCapture.objects.all()]
        parts += [movement.description or "" for movement in StatementMovement.objects.all()]
        parts += [self.personal_bank.name, self.personal_card.name,
                  self.personal_bank.institution, self.personal_card.institution,
                  self.personal_bank.last4, self.personal_card.last4]
        parts += [row.original_filename for row in StatementReconciliationEvidence.objects.all()]
        parts += [row.filename for row in ExpenseReceiptFile.objects.all()]
        return "\n".join(parts)


# ---------------------------------------------------------------------------
# The dated receivable columns: what the window's last day looked like, and
# what the record cannot say about it.
# ---------------------------------------------------------------------------


class DatedReceivablesColumnsTests(IntegratedParityBook):
    """The archive's invoice receivable columns are the accepted dated reading.

    Two rules this integration pinned down:

    * a fact recorded after the window's last day never rewrites that day — a
      June application cannot reduce a May balance (``report_operations``
      ``dated_lifecycle`` / ``later_facts_apart``, the same reading the app's
      aging page shows);
    * where that reading cannot classify an invoice, the archive leaves the
      derived cells **blank** and names the reason. It never substitutes the
      current-state projection, because that would present today's facts as
      history. A blank is a stated gap; a zero would be an invented fact.
    """

    def synthetic_invoice(self, **fields):
        """A second synthetic invoice placed directly on the books, so the
        lifecycle shape the dated reading has to judge is explicit in the test."""
        defaults = {
            "client": self.billing_client, "status": INVOICE_STATUS_SUBMITTED,
            "number": "SYN-M7006-2", "issue_date": datetime.date(2026, 4, 20),
            "due_date": datetime.date(2026, 5, 5),
            "frozen_service_cents": 100000, "frozen_reimbursements_cents": 0,
            "frozen_total_cents": 100000,
            "finalized_at": datetime.datetime(2026, 4, 20, 9, 0,
                                             tzinfo=datetime.timezone.utc),
            "submission_date": datetime.datetime(2026, 4, 21, 9, 0,
                                                tzinfo=datetime.timezone.utc),
        }
        defaults.update(fields)
        return Invoice.objects.create(**defaults)

    def invoice_row(self, members: dict, invoice) -> dict:
        return next(row for row in _rows(members["invoices.csv"])
                    if row["invoice_id"] == str(invoice.pk))

    def test_a_payment_recorded_after_the_window_never_rewrites_the_balance(self):
        members, _manifest = self.open_clean_room(self.download())
        row = self.invoice_row(members, self.invoice)
        self.assertEqual(row["derived_as_of"], MAY_END.isoformat())
        self.assertEqual(row["derived_dated_reading"], "true")
        self.assertEqual(row["derived_receivable_state"], "submitted")
        self.assertEqual(int(row["derived_total_cents"]), INVOICE_TOTAL_CENTS)
        # Only the applications whose own recorded dates had arrived by the
        # window's last day reduce the balance that day showed.
        self.assertEqual(int(row["derived_applied_cents"]), EXPECTED_APPLIED_CENTS)
        self.assertEqual(int(row["derived_balance_cents"]), EXPECTED_BALANCE_CENTS)
        self.assertEqual(row["derived_payment_status"], "partially_paid")
        # The June application is a real fact of June: stated apart, never zero
        # and never folded into May.
        self.assertEqual(int(row["derived_applications_after_window_end_cents"]),
                         JUNE_CENTS)
        self.assertEqual(int(row["derived_applications_after_window_end_count"]), 1)
        # Stated apart is not the same as left out: the application and its
        # receipt still travel as resolvable links.
        applications = _rows(members["payment_applications.csv"])
        june = next(item for item in applications
                    if item["application_id"] == str(self.june_application.pk))
        self.assertEqual(june["effective_date"], JUNE_DATE.isoformat())
        payments = {item["payment_id"] for item in _rows(members["client_payments.csv"])}
        self.assertIn(str(self.june_payment.pk), payments)
        # The one receivable column that is deliberately about today is named as
        # such, and agrees with the live Receivables screen.
        self.assertEqual(row["current_active_receivable"], "true")
        # The shipped active-receivable column is still there, and it answers the
        # window's last day: at 31 May this was a submitted receivable.
        self.assertEqual(row["derived_active_receivable"], "true")

    def test_an_invoice_finalized_after_the_window_end_states_no_amounts(self):
        later = self.synthetic_invoice(
            number="SYN-M7006-LATE", status=INVOICE_STATUS_FINALIZED,
            issue_date=datetime.date(2026, 5, 20),
            finalized_at=datetime.datetime(2026, 6, 20, 9, 0,
                                          tzinfo=datetime.timezone.utc),
            submission_date=datetime.datetime(2026, 6, 22, 9, 0,
                                             tzinfo=datetime.timezone.utc))
        members, manifest = self.open_clean_room(self.download())
        row = self.invoice_row(members, later)
        self.assertEqual(row["derived_receivable_state"], "not_issued")
        self.assertEqual(row["derived_dated_reading"], "false")
        for column in ("derived_total_cents", "derived_applied_cents",
                       "derived_balance_cents", "derived_payment_status",
                       "derived_aging_bucket",
                       "derived_applications_after_window_end_cents",
                       "derived_applications_after_window_end_count"):
            self.assertEqual(row[column], "", column)
        self.assertIn("Issued after the as-of date", row["derived_dated_reading_notes"])
        unresolved = {item["item_kind"] for item in _rows(members["unresolved_items.csv"])
                      if item["reference_id"] == str(later.pk)}
        self.assertIn("receivables_issued_after_as_of", unresolved)
        # The gap is in the derived receivable reading, never in the record: the
        # invoice's own frozen amounts and dates travel unchanged.
        self.assertEqual(int(row["frozen_total_cents"]), 100000)
        self.assertEqual(row["issue_date"], datetime.date(2026, 5, 20).isoformat())
        # The two active-receivable columns disagree here, and that is the point:
        # today this record is an open receivable, and 31 May is not the day it
        # became one. The dated column says the dated thing.
        self.assertEqual(row["derived_active_receivable"], "false")
        self.assertEqual(row["current_active_receivable"], "true")
        self.assertTrue(manifest["ledger"]["every_entry_balanced"])

    def test_an_undated_void_leaves_a_named_gap_rather_than_a_zero(self):
        voided = self.synthetic_invoice(
            number="SYN-M7006-VOID", status=INVOICE_STATUS_VOID,
            finalized_at=None, submission_date=None)
        members, _manifest = self.open_clean_room(self.download())
        row = self.invoice_row(members, voided)
        self.assertEqual(row["derived_receivable_state"], "undated")
        self.assertEqual(row["derived_dated_reading"], "false")
        for column in ("derived_total_cents", "derived_applied_cents",
                       "derived_balance_cents", "derived_payment_status",
                       "derived_applications_after_window_end_cents"):
            self.assertEqual(row[column], "", column)
        self.assertIn("Void with no recorded date", row["derived_dated_reading_notes"])
        unresolved = {item["item_kind"] for item in _rows(members["unresolved_items.csv"])
                      if item["reference_id"] == str(voided.pk)}
        self.assertIn("receivables_undated_void", unresolved)
        # The current-state column answers "what is it today" plainly, and it is
        # not mistaken for a claim about 31 May. A record the reading cannot date
        # leaves even the dated active-receivable answer blank: "the record does
        # not say" is not the same fact as "no".
        self.assertEqual(row["derived_active_receivable"], "")
        self.assertEqual(row["current_active_receivable"], "false")

    def test_a_historical_invoice_keeps_its_amounts_and_stops_being_aged(self):
        retracted = self.synthetic_invoice(
            number="SYN-M7006-RETRACTED",
            retracted_at=datetime.datetime(2026, 5, 20, 9, 0,
                                          tzinfo=datetime.timezone.utc),
            retraction_reference="synthetic retraction")
        members, _manifest = self.open_clean_room(self.download())
        row = self.invoice_row(members, retracted)
        self.assertEqual(row["derived_receivable_state"], "historical")
        self.assertEqual(row["derived_receivable_kind"],
                         "Retracted (awaiting replacement)")
        self.assertEqual(row["derived_dated_reading"], "true")
        # The money it carried at that date is a fact the reading can state.
        self.assertEqual(int(row["derived_total_cents"]), 100000)
        self.assertEqual(int(row["derived_balance_cents"]), 100000)
        self.assertEqual(int(row["derived_applications_after_window_end_cents"]), 0)
        # Aging state is not a historical fact the reading claims: it left the
        # buckets on its retraction date, so those cells stay blank, and a count
        # the reading does not produce is not filled with a zero.
        for column in ("derived_payment_status", "derived_awaiting_submission",
                       "derived_aging_bucket", "derived_days_past_due_as_of_window_end",
                       "derived_applications_after_window_end_count"):
            self.assertEqual(row[column], "", column)
        # It had left active A/R by its retraction date, and it is not in active
        # A/R today either: here the dated answer and today's answer happen to
        # agree, and both are stated.
        self.assertEqual(row["derived_active_receivable"], "false")
        self.assertEqual(row["current_active_receivable"], "false")

    def test_the_shipped_active_receivable_column_still_exists_and_is_dated(self):
        """Schema compatibility: the column every earlier archive carried is
        still there, with a value that answers the window's last day, and the
        today-shaped answer is a separately named column beside it."""
        members, _manifest = self.open_clean_room(self.download())
        row = self.invoice_row(members, self.invoice)
        for column in ("derived_as_of", "derived_receivable_state",
                       "derived_active_receivable", "current_active_receivable"):
            self.assertIn(column, row, column)
        self.assertEqual(row["derived_as_of"], MAY_END.isoformat())
        self.assertEqual(row["derived_active_receivable"], "true")
        self.assertEqual(row["current_active_receivable"], "true")
        # They can carry the same word without being the same question: the
        # ``test_an_invoice_finalized_after_the_window_end_states_no_amounts``
        # case above is where they part company, and that is the difference this
        # pair of column names exists to make.

    def test_a_receivables_gap_about_a_record_outside_the_window_stays_out(self):
        """The dated reading scans the whole book; the package carries a window.

        A disclosed gap is an open item about a specific record. Listing the gaps
        of records this package does not carry would put an unrelated,
        out-of-window record into a narrow export, so the disclosed list is
        scoped to the identities the export actually carries.
        """
        here = self.synthetic_invoice(number="SYN-M7006-VOID-HERE",
                                      status=INVOICE_STATUS_VOID,
                                      finalized_at=None, submission_date=None)
        elsewhere = self.synthetic_invoice(
            number="SYN-M7006-VOID-THERE", status=INVOICE_STATUS_VOID,
            issue_date=datetime.date(2026, 9, 15),
            finalized_at=None, submission_date=None)
        members, _manifest = self.open_clean_room(self.download())

        carried = {row["invoice_id"] for row in _rows(members["invoices.csv"])}
        self.assertIn(str(here.pk), carried)
        self.assertNotIn(str(elsewhere.pk), carried,
                        "an unlinked September invoice is not part of an April-May package")

        unresolved = _rows(members["unresolved_items.csv"])
        named = {row["reference_id"] for row in unresolved
                 if row["item_kind"] == "receivables_undated_void"}
        self.assertIn(str(here.pk), named,
                      "the gap of a record this package carries is an open item")
        self.assertNotIn(str(elsewhere.pk), named,
                         "the same gap about a record outside the window is not named here")
        for row in unresolved:
            if row["item_kind"].startswith("receivables_"):
                self.assertIn(row["reference_id"], carried,
                              f"{row['item_kind']} names a record the package does not carry")


# ---------------------------------------------------------------------------
# Scope closure: a window whose in-scope records reach outside it.
# ---------------------------------------------------------------------------


class ScopeClosureTests(IntegratedParityBook):
    """The defect this integrated run found in the accepted archive builder.

    ``_operational_scope`` closes scope by link, in a fixpoint loop. For a window
    that starts *after* an allocated work week — May, for an April week billed on
    an invoice paid in May — the linked week is outside the window, so the loop
    reached its linked-record branch, re-added the week it had already collected,
    and set the "something grew" flag unconditionally. The loop never reached its
    fixpoint and the export never returned. The fix records growth only when a
    scope collection actually gained a key.
    """

    def test_a_linked_out_of_window_work_week_closes_once_and_keeps_its_lineage(self):
        request = self.request(start=MAY_START, end=MAY_END)
        built = self.download(request=request)          # terminates, writes nothing
        members, manifest = self.open_clean_room(built)

        weeks = {row["work_week_id"]: row for row in _rows(members["work_weeks.csv"])}
        billed = weeks[str(self.billed_week.pk)]
        self.assertLess(billed["service_end_date"], MAY_START.isoformat(),
                        "this week is service-dated entirely before the window")
        self.assertEqual([str(pk) for pk in json.loads(billed["allocated_invoice_ids"])],
                         [str(self.invoice.pk)])
        self.assertEqual(int(billed["allocated_cents"]), INVOICE_TOTAL_CENTS)
        self.assertEqual(billed["unbilled"], "false")

        # The invoice itself is issued before the window too, and it is in scope
        # only because an application inside the window points at it.
        invoices = {row["invoice_id"]: row for row in _rows(members["invoices.csv"])}
        invoice = invoices[str(self.invoice.pk)]
        self.assertEqual(invoice["scope_band"], "linked")
        self.assertLess(invoice["issue_date"], MAY_START.isoformat())
        self.assertEqual(int(invoice["frozen_total_cents"]), INVOICE_TOTAL_CENTS)
        self.assertEqual(int(invoice["derived_applied_cents"]), EXPECTED_APPLIED_CENTS)
        self.assertEqual(int(invoice["derived_balance_cents"]), EXPECTED_BALANCE_CENTS)

        # Closure is by link, not by a wider date guess: the confirmed week that
        # was never billed has no link into May and is not swept in.
        self.assertNotIn(str(self.unbilled_week.pk), weeks)

        # The out-of-window June application stays a resolvable link, and its
        # payment travels with it rather than being dropped mid-chain.
        applications = {row["application_id"]: row
                        for row in _rows(members["payment_applications.csv"])
                        if row["invoice_id"] == str(self.invoice.pk)}
        june = next(row for row in applications.values()
                    if row["effective_date"] == JUNE_DATE.isoformat())
        self.assertEqual(june["payment_id"], str(self.june_payment.pk))
        payments = {row["payment_id"] for row in _rows(members["client_payments.csv"])}
        self.assertIn(str(self.june_payment.pk), payments)
        self.assertIn(str(self.partial_payment.pk), payments)

        # The closure is a read: the ledger control totals are the same figures
        # the accepted April-May export carries.
        baseline = self.open_clean_room(self.download())[1]
        self.assertEqual(manifest["ledger"]["journal_debit_cents"],
                         baseline["ledger"]["journal_debit_cents"])
        self.assertTrue(manifest["ledger"]["every_entry_balanced"])
        self.assertTrue(manifest["counts_total"]["csv_rows"] > 0)

    def test_a_later_window_carries_the_earlier_window_lines_without_changing_them(self):
        """Two windows on one book: the carried/period split moves, the journal
        lines themselves do not, and the whole journal still balances."""
        may_members, may_manifest = self.open_clean_room(
            self.download(request=self.request(start=MAY_START, end=MAY_END)))
        april_members, april_manifest = self.open_clean_room(
            self.download(request=self.request(start=APRIL_START, end=APRIL_END)))

        def key(row: dict) -> tuple:
            return (row["entry_id"], row["code"], row["direction"], row["amount_cents"])

        april_lines = {key(row) for row in _rows(april_members["journal_lines.csv"])}
        may_lines = {key(row) for row in _rows(may_members["journal_lines.csv"])}
        self.assertTrue(april_lines <= may_lines,
                        "every line the April window posted is carried into May")
        self.assertEqual({row["entry_id"] for row in _rows(may_members["journal_lines.csv"])
                          if row["band"] == "period"},
                         {row["entry_id"] for row in _rows(may_members["journal_entries.csv"])
                          if row["band"] == "period"})
        # Each window's own journal balances; the carried band of the later
        # window is exactly the earlier window's whole export.
        self.assertEqual(may_manifest["ledger"]["journal_debit_cents"],
                         may_manifest["ledger"]["journal_credit_cents"])
        self.assertEqual(may_manifest["ledger"]["carried_line_count"]
                         + may_manifest["ledger"]["period_line_count"],
                         may_manifest["ledger"]["line_count"])
        self.assertEqual(may_manifest["ledger"]["carried_line_count"],
                         april_manifest["ledger"]["line_count"],
                         "the May export carries the April export's every line")
        self.assertEqual(may_manifest["ledger"]["journal_debit_cents"],
                         may_manifest["ledger"]["opening_totals"]["debit_cents"]
                         + may_manifest["ledger"]["period_totals"]["debit_cents"])


# ---------------------------------------------------------------------------
# The owner's own pages: the totals the reports show are the totals the archive
# carries, and the download is the owner's approved selection.
# ---------------------------------------------------------------------------


class OwnerPageParityTests(IntegratedParityBook):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(username="synthetic-owner",
                                             password="synthetic-password")
        self.client.force_login(self.owner)

    def test_the_owner_pages_produce_the_archive_the_reports_show(self):
        query = APRIL_MAY_QUERY
        trial_page = self.client.get(f"/reports/trial-balance/?{query}")
        pnl_page = self.client.get(f"/reports/profit-and-loss/?{query}")
        cash_page = self.client.get(f"/reports/cash-movement/?{query}")
        aging_page = self.client.get(f"/reports/receivables-aging/?{query}")
        for page in (trial_page, pnl_page, cash_page, aging_page):
            self.assertEqual(page.status_code, 200)
        trial_report = trial_page.context["report"]
        pnl_report = pnl_page.context["report"]
        cash_report = cash_page.context["report"]
        aging_report = aging_page.context["report"]

        preview_page = self.client.get(f"/export/archive/?{query}")
        self.assertEqual(preview_page.status_code, 200)
        body = preview_page.content.decode()
        token = re.search(r'name="token" value="([^"]+)"', body)
        digest = re.search(r"Selection digest: <code>([0-9a-f]{64})</code>", body)
        self.assertIsNotNone(token, "the preview page carries its signed approval")
        self.assertIsNotNone(digest, "the preview page shows the digest it signs")
        # The page and the ledger reports carry the same coverage label. Both
        # pages show the shared rendering, whose key is "status".
        self.assertEqual(preview_page.context["coverage"]["status"],
                         trial_report["coverage"]["status"])

        response = self.client.post("/export/archive/download/", {
            "package": "business", "start": APRIL_START.isoformat(),
            "end": MAY_END.isoformat(), "token": token.group(1),
            "acknowledge_omissions": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        self.assertIn(response["X-Export-Selection-Digest"], digest.group(1))
        members, manifest = self.open_clean_room(b"".join(response.streaming_content))

        # The downloaded archive holds the figures the pages showed.
        for band in ("opening", "period", "ending"):
            self.assertEqual(manifest["trial_balance_totals"][band],
                             trial_report[f"{band}_totals"], band)
        self.assertEqual(manifest["ledger"]["journal_balanced"], True)
        trial_rows = {row["code"]: row for row in _rows(members["trial_balance.csv"])}
        for account in cash_report["accounts"]:
            self.assertEqual(int(trial_rows[account["code"]]["ending_balance_cents"]),
                             account["ending_balance_cents"], account["code"])
        self.assertEqual(manifest["counts_total"]["csv_rows"],
                         sum(int(entry["rows"]) for entry in manifest["files"]
                             if entry["rows"] is not None))
        invoices = {row["invoice_id"]: row for row in _rows(members["invoices.csv"])}
        aging_row = next(row for bucket in aging_report["buckets"]
                         for row in bucket["invoices"]
                         if row["invoice_id"] == self.invoice.pk)
        self.assertEqual(int(invoices[str(self.invoice.pk)]["derived_balance_cents"]),
                         aging_row["balance_cents"])
        self.assertEqual(manifest["coverage"]["window_status"],
                         trial_report["coverage"]["status"])
        self.assertEqual(manifest["approval"]["approved_by"], "synthetic-owner")

        # The adapters derive from these exact bytes and claim no completed import.
        built = self.download()
        package = adapters.build_target_adapters(built)
        adapter_members, adapter_manifest = self.verify_declared(
            package, manifest_name="adapter-manifest.json", readme_name="ADAPTERS.md")
        self.assertEqual(adapter_manifest["archive"]["selection_digest"],
                         built["manifest"]["digests"]["selection_digest"])
        readme = adapter_members["ADAPTERS.md"].decode("utf-8")
        self.assertIn("unverified", (readme + json.dumps(adapter_manifest)).lower())
        self.assertNotIn("import complete", readme.lower())

    def test_the_export_pages_are_login_gated_and_never_write(self):
        counts = self.snapshot()["counts"]
        self.client.logout()
        for path in ("/export/archive/", "/export/archive/preview/",
                     "/export/archive/download/", "/export/adapters/",
                     "/export/adapters/build/", "/reports/trial-balance/",
                     "/reports/preparer-packet/"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 302, path)
            self.assertIn("login", response["Location"], path)
        self.assertEqual(self.client.post("/export/archive/download/", {}).status_code, 302)
        self.assertEqual(self.client.post("/export/adapters/build/", {}).status_code, 302)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get("/export/archive/download/").status_code, 405)
        self.assertEqual(self.client.get("/export/adapters/").status_code, 200)
        self.assertEqual(self.snapshot()["counts"], counts)
