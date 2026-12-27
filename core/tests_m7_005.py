"""M7-005 focused tests: the GnuCash and QuickBooks Online adapters built from the
canonical M7-004 archive.

What each test is for, in the ticket's own terms (``M7_005_TICKET.md``,
``V1_PORTABILITY.md``, ``M7_ROADMAP.md``):

* **the archive is the only input** — the adapter package names the approved archive,
  repeats its digests, and refuses a hand-assembled dict, a personal-register archive,
  and an archive whose bytes no longer match the manifest the archive itself recorded;
* **exact integer money** — every target amount is the archive's own minor unit,
  rendered with a fixed two-place exponent, each transaction's splits sum to zero
  cents, the rendered debit and credit totals equal the totals the archive declares for
  the same entries, and the per-account nets equal the archive's journal lines;
* **stable IDs survive** — the canonical entry id names the target transaction in both
  layouts, the canonical line id travels in the per-split memo/description, and the
  canonical ledger code travels as the target account code/number;
* **a multi-split entry and a reversal really are there** — one target transaction per
  canonical entry, consecutive splits sharing a Transaction ID, and the walkthrough
  correction chain present as an exact opposite posting with its links in the notes;
* **the QuickBooks layouts are compared, not claimed** — the chart precedes the journal,
  every journal line names an account the chart file creates, debits equal credits, and
  every Type/Detail Type the adapter refused to invent is declared as needing the
  owner's mapping choice;
* **duplicate revenue is refused** — ``journal-and-invoices`` and ``invoices-only`` are
  refusals that write nothing, the receipt postings an invoice import would duplicate are
  disclosed in exact cents, and no invoice or customer file exists in the package;
* **limitations are disclosed** — every fact the target layouts cannot carry is a row
  with a reason, where the fact still lives, and the document the layout was read from;
* **the owner path is authenticated and approval-bound** — the adapter page is
  login-gated, the build is refused without the owner's own signed preview, for another
  user's token, for a changed book, for a personal package, and for a refused strategy;
* **the account tree survives the adapter** — a canonical parent is named by the tree the
  archive describes and emitted exactly once with its own code, never duplicated as an
  adapter grouping account; a deep hierarchy arrives parent-before-child; a label that had
  to be disambiguated stays disambiguated in every column and in every account below it;
  a parent cycle or a parent the archive does not export is refused instead of invented;
* **the account tree is checked against the target's own type rule** — a child is *not*
  required to match its parent: Asset under Liability, Liability under Asset, Income under
  Expense and Expense under Income are emitted with each account keeping its own canonical
  type, while a pair GnuCash's engine rejects — an Asset or Liability child under an Income,
  Expense or Equity parent, an Income or Expense child under an Asset, Liability or Equity
  parent, or an Equity child under anything but an Equity parent — refuses the build and
  writes nothing. The rule cites the current engine functions and the manual, and the account
  CSV import stays marked unverified because no GnuCash was run in these tests;
* **the adapter page is reachable from the export page** — the export preview links to the
  adapter preview and the adapter page links back, and neither link skips a preview or an
  approval.

Boundary: no QuickBooks Desktop IIF, no live QuickBooks call, no claim that any import
succeeded, no invoice-import mode, and no whole-book migration claim. GnuCash itself is
not run here: the clean synthetic import is run outside this app by the reviewer.
"""

from __future__ import annotations

import datetime
import hashlib
import io
import json
import os
import re
import unittest
import zipfile
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import User
from django.core import signing
from django.utils import timezone

from core import export_adapter_views as adapter_views
from core import export_adapters as adapters
from core import export_archive as archive
from core import export_evidence as evidence
from core import ledger_mapping
from core.models import (
    ClientPayment,
    ExpenseCapture,
    Invoice,
    JournalEntry,
    LedgerAccount,
    StatementImport,
    StatementMovement,
)

from .tests_m7_001 import APRIL_START, MAY_END
from .tests_m7_002 import card_code
from .tests_m7_004 import ExportBookTestBase

APRIL_MAY_QUERY = "start=2026-04-01&end=2026-05-31"

ADAPTER_MEMBERS = (adapters.MEMBER_MANIFEST, adapters.MEMBER_README,
                   adapters.GNUCASH_ACCOUNTS_MEMBER,
                   adapters.GNUCASH_TRANSACTIONS_MEMBER,
                   adapters.GNUCASH_ACCOUNT_MAP_MEMBER, adapters.QBO_ACCOUNTS_MEMBER,
                   adapters.QBO_JOURNALS_MEMBER, adapters.QBO_ACCOUNT_MAP_MEMBER,
                   adapters.MEMBER_RECEIPT_EXPOSURE, adapters.MEMBER_LIMITATIONS)


def cents_of(text) -> int:
    """One target amount cell, read back into exact minor units. Two decimal places are
    required: an amount the adapter rendered loosely would fail here, not pass."""
    text = str(text).strip()
    if not re.fullmatch(r"-?\d+\.\d{2}", text):
        raise AssertionError(f"{text!r} is not an exact two-place amount")
    return int((Decimal(text) * 100).to_integral_exact())


MIXED_CHARGE_DATE = datetime.date(2026, 5, 12)
MIXED_EVENT_KEY = "evt-synthetic-mixed-card-charge-1"
MIXED_EXPENSE_CODE = "5000"          # Supplies & Small Equipment
MIXED_DRAW_CODE = "3200"             # Owner Draws
MIXED_BUSINESS_CENTS = 7000
MIXED_PERSONAL_CENTS = 3000
MIXED_TOTAL_CENTS = MIXED_BUSINESS_CENTS + MIXED_PERSONAL_CENTS


class MultiSplitAdapterBook(ExportBookTestBase):
    """The shared M7 book plus one reviewed mixed-use charge on the **business** card.

    The ticket requires a multi-split transaction, and the shared book's postings are
    all two-line. This adds one through the accepted posting adapter the M7-002/M4-003
    book already uses (``core.ledger_mapping.post_purchase_on_card``, the charted rule
    "business card purchase with a reviewed split"): Dr Supplies & Small Equipment
    7000, Dr Owner Draws 3000, Cr the business card liability 10000. It is a real
    balanced three-split posting of this app's own rules, not a hand-written journal.
    """

    def setUp(self):
        super().setUp()
        self.mixed_charge = ledger_mapping.post_purchase_on_card(
            event_key=MIXED_EVENT_KEY, charge_date=MIXED_CHARGE_DATE,
            card_account=self.card, expense_ledger_code=MIXED_EXPENSE_CODE,
            business_cents=MIXED_BUSINESS_CENTS, personal_cents=MIXED_PERSONAL_CENTS,
            actor="synthetic owner",
            reason="Synthetic mixed-use business card charge: part equipment, part "
                   "personal use of business funds.",
            source_refs=[{"kind": "reviewed_purchase", "ref": MIXED_EVENT_KEY}])
        self.assertTrue(self.mixed_charge.created,
                        "the mixed-use charge must post once, not be deduped away")
        self.mixed_entry_id = str(self.mixed_charge.entry_id)


# ---------------------------------------------------------------------------
# Adapters built from the approved archive: accounting parity with the archive.
# ---------------------------------------------------------------------------


class AdapterParityTests(MultiSplitAdapterBook):
    """The adapter package is a rendering of the approved archive, so every figure in
    it can be checked against the archive's own rows in integer cents."""

    def setUp(self):
        super().setUp()
        self.built = self.download()
        self.archive_members = self.members(self.built)
        self.package = adapters.build_target_adapters(self.built)
        self.package_members = self.members(self.package)

    # --- helpers ---------------------------------------------------------------
    def member_rows(self, name: str) -> list:
        self.assertIn(name, self.package_members, f"{name} is not in the adapter package")
        return self.rows(self.package_members[name])

    def archive_rows(self, name: str) -> list:
        return self.rows(self.archive_members[name])

    def gnucash_code_by_name(self) -> dict:
        return {row["Full Account Name"]: row["Account Code"]
                for row in self.member_rows(adapters.GNUCASH_ACCOUNTS_MEMBER)
                if row["Account Code"]}

    def archive_entries(self) -> dict:
        entries = {row["entry_id"]: row for row in self.archive_rows("journal_entries.csv")}
        for line in self.archive_rows("journal_lines.csv"):
            entries[line["entry_id"]].setdefault("lines", []).append(line)
        return entries

    # --- the archive is the only input ----------------------------------------
    def test_the_package_names_the_approved_archive_it_came_from(self):
        manifest = self.package["manifest"]
        archive_manifest = self.built["manifest"]
        self.assertEqual(manifest["archive"]["selection_digest"],
                         archive_manifest["digests"]["selection_digest"])
        self.assertEqual(manifest["archive"]["records_digest"],
                         archive_manifest["digests"]["records_digest"])
        self.assertEqual(manifest["archive"]["archive_sha256"],
                         hashlib.sha256(self.built["bytes"]).hexdigest())
        self.assertEqual(manifest["archive"]["archive_filename"], self.built["filename"])
        self.assertEqual(manifest["archive"]["archive_kind"], "business-book")
        self.assertEqual(manifest["archive"]["economic_window"],
                         archive_manifest["economic_window"])
        # The approval the owner gave travels into the adapter manifest, so a recipient
        # can see which approved selection these target files derive from.
        self.assertEqual(manifest["archive"]["approval"]["approved_selection_digest"],
                         archive_manifest["digests"]["selection_digest"])
        for entry in manifest["files"]:
            payload = self.package_members[entry["path"]]
            self.assertEqual(entry["sha256"], hashlib.sha256(payload).hexdigest())
            self.assertEqual(entry["bytes"], len(payload))
            self.assertEqual(entry["rows"], max(payload.count(b"\r\n") - 1, 0))
        self.assertEqual(sorted(manifest["files"], key=lambda row: row["path"]),
                         sorted(({"path": name, "kind": "adapter-csv",
                                  "sha256": hashlib.sha256(
                                      self.package_members[name]).hexdigest(),
                                  "bytes": len(self.package_members[name]),
                                  "rows": max(self.package_members[name].count(b"\r\n") - 1, 0)}
                                 for name in manifest["member_order"]),
                                key=lambda row: row["path"]))

    def test_a_hand_assembled_dict_or_a_personal_archive_is_refused(self):
        with self.assertRaises(adapters.AdapterInputError) as caught:
            adapters.build_target_adapters({"bytes": b"not an archive"})
        self.assertIn("build_export_archive", str(caught.exception))
        personal = self.download(package=evidence.PACKAGE_PERSONAL)
        with self.assertRaises(adapters.AdapterInputError) as caught:
            adapters.build_target_adapters(personal)
        self.assertIn("personal", str(caught.exception).lower())
        self.assertIn("V1_PORTABILITY", str(caught.exception))

    def test_an_archive_that_no_longer_matches_its_own_manifest_is_refused(self):
        """The owner approved these exact bytes. A member that changed afterwards is
        refused, so an adapter can never be built from a tampered package."""
        tampered = dict(self.archive_members)
        lines = tampered["journal_lines.csv"].decode("utf-8").split("\r\n")
        header, data = lines[0], [line for line in lines[1:] if line]
        self.assertTrue(len(data) > 1)
        tampered["journal_lines.csv"] = ("\r\n".join([header] + data[1:])).encode("utf-8")
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as rebuilt:
            for name, payload in tampered.items():
                rebuilt.writestr(name, payload)
        forged = {"bytes": buffer.getvalue(), "manifest": self.built["manifest"],
                  "filename": self.built["filename"], "content_type": "application/zip"}
        with self.assertRaises(adapters.AdapterInputError) as caught:
            adapters.build_target_adapters(forged)
        self.assertIn("journal_lines.csv", str(caught.exception))
        self.assertIn("manifest", str(caught.exception))

    def test_building_twice_from_the_same_approved_archive_is_identical(self):
        again = adapters.build_target_adapters(self.built)
        self.assertEqual(again["bytes"], self.package["bytes"])
        self.assertEqual(again["manifest"], self.package["manifest"])

    # --- exact money ----------------------------------------------------------
    def test_every_target_amount_is_the_archive_amount_in_exact_cents(self):
        expected: dict = {}
        for line in self.archive_rows("journal_lines.csv"):
            key = (line["entry_id"], line["code"])
            expected[key] = expected.get(key, 0) + int(line["signed_cents"])
        codes = self.gnucash_code_by_name()
        actual: dict = {}
        for row in self.member_rows(adapters.GNUCASH_TRANSACTIONS_MEMBER):
            entry_id = row["Transaction ID"].split("JE-")[1]
            code = codes[row["Full Account Name"]]
            amount = cents_of(row["Amount Num"])
            actual[(entry_id, code)] = actual.get((entry_id, code), 0) + amount
        self.assertEqual(actual, expected,
                         "the GnuCash splits are not the archive's splits, entry by entry "
                         "and account by account")
        totals = self.package["manifest"]["totals"]
        self.assertEqual(totals["rendered_debit_cents"], totals["declared_debit_cents"])
        self.assertEqual(totals["rendered_credit_cents"], totals["declared_credit_cents"])
        self.assertEqual(totals["rendered_debit_cents"],
                         sum(int(line["amount_cents"]) for line in
                             self.archive_rows("journal_lines.csv")
                             if line["direction"] == "debit"))
        # The archive's own declared ending trial-balance totals, unchanged.
        declared = {row["band"]: row for row in self.archive_rows("trial_balance_totals.csv")}
        self.assertEqual(totals["trial_balance_ending_debit_cents"],
                         int(declared["ending"]["debit_cents"]))
        self.assertEqual(totals["trial_balance_ending_credit_cents"],
                         int(declared["ending"]["credit_cents"]))
        # A clean import must reproduce the archive's net trial balance too.
        self.assertEqual(totals["trial_balance_net_debit_cents"],
                         totals["trial_balance_net_credit_cents"])
        self.assertEqual(totals["trial_balance_net_debit_cents"],
                         sum(int(row["debit_balance_cents"])
                             for row in self.archive_rows("trial_balance.csv")))
        nets: dict = {}
        for row in self.member_rows(adapters.GNUCASH_TRANSACTIONS_MEMBER):
            code = codes[row["Full Account Name"]]
            nets[code] = nets.get(code, 0) + cents_of(row["Amount Num"])
        for row in self.archive_rows("trial_balance.csv"):
            self.assertEqual(nets.get(row["code"], 0),
                             int(row["ending_debit_cents"]) - int(row["ending_credit_cents"]),
                             f"account {row['code']} would import at a different balance "
                             "than the archive reports")

    def test_every_rendered_transaction_balances_to_zero_cents(self):
        blocks = self.package["manifest"]["totals"]
        self.assertEqual(blocks["entries"], len(self.archive_rows("journal_entries.csv")))
        per_transaction: dict = {}
        for row in self.member_rows(adapters.GNUCASH_TRANSACTIONS_MEMBER):
            per_transaction[row["Transaction ID"]] = (
                per_transaction.get(row["Transaction ID"], 0) + cents_of(row["Amount Num"]))
        self.assertTrue(per_transaction)
        for transaction_id, total in per_transaction.items():
            self.assertEqual(total, 0, f"{transaction_id} does not balance to zero cents")

    # --- a multi-split entry and a reversal ------------------------------------
    def test_a_multi_split_entry_is_one_transaction_with_every_split_intact(self):
        entries = self.archive_entries()
        mixed = entries[self.mixed_entry_id]
        self.assertEqual(len(mixed["lines"]), 3,
                         "the mixed-use charge posts three balanced splits")
        self.assertEqual({line["code"]: int(line["signed_cents"]) for line in mixed["lines"]},
                         {MIXED_EXPENSE_CODE: MIXED_BUSINESS_CENTS,
                          MIXED_DRAW_CODE: MIXED_PERSONAL_CENTS,
                          card_code(self): -MIXED_TOTAL_CENTS},
                         "the archive's own splits must be the posted ones")
        multi = [entry_id for entry_id, entry in entries.items() if len(entry["lines"]) > 2]
        self.assertIn(self.mixed_entry_id, multi)
        totals = self.package["manifest"]["totals"]
        self.assertEqual(totals["multi_split_entries"], len(multi))
        rows = self.member_rows(adapters.GNUCASH_TRANSACTIONS_MEMBER)
        codes = self.gnucash_code_by_name()
        seen: list = []
        counts: dict = {}
        for row in rows:
            transaction_id = row["Transaction ID"]
            if not seen or seen[-1] != transaction_id:
                self.assertNotIn(transaction_id, seen,
                                 f"{transaction_id} reappears after its block ended: "
                                 "GnuCash's multi-split import groups consecutive lines")
                seen.append(transaction_id)
            counts[transaction_id] = counts.get(transaction_id, 0) + 1
        for entry_id in multi:
            transaction_id = f"JE-{entry_id}"
            self.assertIn(transaction_id, seen)
            self.assertEqual(counts[transaction_id], len(entries[entry_id]["lines"]))
            block = [row for row in rows if row["Transaction ID"] == transaction_id]
            self.assertEqual(sorted(codes[row["Full Account Name"]] for row in block),
                             sorted(line["code"] for line in entries[entry_id]["lines"]),
                             "a multi-split transaction must keep every account the "
                             "archive's entry split across")
            self.assertEqual({row["Date"] for row in block},
                             {entries[entry_id]["economic_date"]})
            self.assertEqual({row["Commodity/Currency"] for row in block},
                             {entries[entry_id]["currency"]})
            # The archive's own reason text is the transaction description, not an
            # adapter-invented phrase.
            if entries[entry_id]["reason"]:
                self.assertEqual({row["Description"] for row in block},
                                 {entries[entry_id]["reason"]})

    def test_a_reversal_and_its_replacement_arrive_as_an_exact_opposite_chain(self):
        entries = self.archive_entries()
        reversals = [row for row in entries.values() if row["entry_type"] == "reversal"]
        corrections = [row for row in entries.values() if row["entry_type"] == "correction"]
        self.assertTrue(reversals and corrections,
                        "the shared book's walkthrough re-split must be in the archive")
        rows = self.member_rows(adapters.GNUCASH_TRANSACTIONS_MEMBER)
        codes = self.gnucash_code_by_name()

        def block_amounts(entry_id: str) -> dict:
            amounts: dict = {}
            for row in rows:
                if row["Transaction ID"] != f"JE-{entry_id}":
                    continue
                code = codes[row["Full Account Name"]]
                amounts[code] = amounts.get(code, 0) + cents_of(row["Amount Num"])
            return amounts

        totals = self.package["manifest"]["totals"]
        self.assertGreaterEqual(totals["reversal_or_replacement_entries"], 2)
        for reversal in reversals:
            original = reversal["reverses_entry_id"]
            self.assertIn(original, entries, "the reversed entry must travel with its reversal")
            reversed_amounts, original_amounts = block_amounts(reversal["entry_id"]), \
                block_amounts(original)
            self.assertEqual(reversed_amounts, {code: -value for code, value
                                                in original_amounts.items()},
                             "a reversal must be the exact opposite posting, in cents")
            notes = next(row["Notes"] for row in rows
                         if row["Transaction ID"] == f"JE-{reversal['entry_id']}"
                         and row["Notes"])
            self.assertIn(f"reverses {original}", notes)
            self.assertIn(f"reversed_by {reversal['entry_id']}",
                          next(row["Notes"] for row in rows
                               if row["Transaction ID"] == f"JE-{original}" and row["Notes"]))
        for correction in corrections:
            replaced = correction["replaces_entry_id"]
            self.assertIn(replaced, entries)
            notes = next(row["Notes"] for row in rows
                         if row["Transaction ID"] == f"JE-{correction['entry_id']}"
                         and row["Notes"])
            self.assertIn(f"replaces {replaced}", notes)
            # The replaced entry is still there: a correction is a new linked posting,
            # never an overwrite of the original target transaction.
            self.assertIn(f"JE-{replaced}",
                          {row["Transaction ID"] for row in rows})

    # --- stable IDs -----------------------------------------------------------
    def test_stable_ids_survive_into_both_target_layouts(self):
        entries = self.archive_entries()
        expected_ids = {f"JE-{entry_id}" for entry_id in entries}
        gnucash = self.member_rows(adapters.GNUCASH_TRANSACTIONS_MEMBER)
        qbo = self.member_rows(adapters.QBO_JOURNALS_MEMBER)
        self.assertEqual({row["Transaction ID"] for row in gnucash}, expected_ids)
        self.assertEqual({row["Journal No."] for row in qbo}, expected_ids)
        # The canonical entry id is also the target transaction number.
        self.assertEqual({row["Number"] for row in gnucash}, set(entries))
        # Every canonical journal line id is traceable from the target split.
        for line in self.archive_rows("journal_lines.csv"):
            self.assertTrue(any(f"line {line['line_id']}" in row["Memo"]
                                and row["Transaction ID"] == f"JE-{line['entry_id']}"
                                for row in gnucash),
                            f"line {line['line_id']} is not traceable in the GnuCash memo")
            self.assertTrue(any(f"[canonical line {line['line_id']}]" in row["Journal/Description"]
                                and row["Journal No."] == f"JE-{line['entry_id']}"
                                for row in qbo),
                            f"line {line['line_id']} is not traceable in the QuickBooks line")
        # The canonical ledger code is the target account code/number.
        chart = self.archive_rows("chart_of_accounts.csv")
        self.assertEqual({row["Account Code"] for row in
                          self.member_rows(adapters.GNUCASH_ACCOUNTS_MEMBER)
                          if row["Account Code"]},
                         {row["code"] for row in chart})
        self.assertEqual({row["Number"] for row in self.member_rows(adapters.QBO_ACCOUNTS_MEMBER)},
                         {row["code"] for row in chart
                          if row["posting_allowed"] == "true"})

    # --- the QuickBooks layouts, compared against the archive -------------------
    def test_the_quickbooks_chart_precedes_the_journal_and_covers_every_line(self):
        manifest = self.package["manifest"]
        target = manifest["targets"]["quickbooks-online"]
        self.assertEqual(target["import_order"],
                         [adapters.QBO_ACCOUNTS_MEMBER, adapters.QBO_JOURNALS_MEMBER])
        chart_names = {row["Account Name"]
                       for row in self.member_rows(adapters.QBO_ACCOUNTS_MEMBER)}
        journals = self.member_rows(adapters.QBO_JOURNALS_MEMBER)
        self.assertTrue(journals)
        for row in journals:
            self.assertIn(row["Account Name"], chart_names,
                          "Intuit's journal import requires the account to already exist")
            self.assertRegex(row["Journal Date"], r"^\d{4}-\d{2}-\d{2}$")
            debits, credits = row["Debits"], row["Credits"]
            self.assertNotEqual((debits == "") == (credits == ""),
                                f"line {row['Journal/Description']!r} must fill exactly one "
                                "of Debits and Credits")
        debit_total = sum(cents_of(row["Debits"]) for row in journals if row["Debits"])
        credit_total = sum(cents_of(row["Credits"]) for row in journals if row["Credits"])
        self.assertEqual(debit_total, credit_total)
        totals = manifest["totals"]
        self.assertEqual(debit_total, totals["declared_debit_cents"])
        self.assertEqual(credit_total, totals["declared_credit_cents"])
        self.assertEqual(len(journals), totals["journal_lines"])
        self.assertEqual(len(journals), len(self.archive_rows("journal_lines.csv")))

    def test_every_quickbooks_type_the_adapter_refused_to_invent_is_declared(self):
        mapping = self.member_rows(adapters.QBO_ACCOUNT_MAP_MEMBER)
        chart = {row["code"]: row for row in self.archive_rows("chart_of_accounts.csv")}
        blank = [row for row in mapping if not row["target_type"]]
        self.assertTrue(blank)
        for row in blank:
            self.assertTrue(row["target_type_basis"].startswith("needs human mapping"),
                            f"{row['canonical_code']} is blank without saying why")
            self.assertEqual(row["target_detail_type"], "")
            self.assertIn("choose account types and detail types", row["target_detail_basis"])
        cash = [row for row in mapping if row["canonical_role"] == "asset_cash"]
        self.assertTrue(cash)
        for row in cash:
            self.assertEqual(row["target_type"], adapters.QBO_TYPE_CASH_AND_CASH_EQUIVALENTS)
            self.assertIn("verified sample row", row["target_type_basis"])
        for row in mapping:
            if row["canonical_category"] == "income":
                self.assertEqual(row["target_type"], adapters.QBO_TYPE_INCOME)
        # The mapping report repeats the canonical identity it cannot carry over.
        for row in mapping:
            source = chart[row["canonical_code"]]
            self.assertEqual(row["canonical_label"], source["label"])
            self.assertEqual(row["canonical_category"], source["category"])
            self.assertEqual(row["canonical_role"], source["role"])
            self.assertEqual(row["canonical_currency"], source["currency"])

    def test_an_operational_view_account_is_a_gnucash_placeholder_and_absent_from_quickbooks(self):
        non_posting = [row for row in self.archive_rows("chart_of_accounts.csv")
                       if row["posting_allowed"] != "true"]
        self.assertTrue(non_posting, "the accepted chart holds the operational A/R view")
        accounts = self.member_rows(adapters.GNUCASH_ACCOUNTS_MEMBER)
        for row in non_posting:
            target = next(item for item in accounts if item["Account Code"] == row["code"])
            self.assertEqual(target["Placeholder"], "TRUE",
                             f"{row['code']} is not posting-eligible, so nothing may be "
                             "entered in it in GnuCash either")
            self.assertIn("no posting-eligible lines", target["Notes"])
            self.assertIn("Placeholder", target["Notes"])
            self.assertNotIn(row["code"],
                             {item["Number"] for item in
                              self.member_rows(adapters.QBO_ACCOUNTS_MEMBER)},
                             "a chart account with no posting-eligible lines is not "
                             "emitted into QuickBooks")
            mapping = next(item for item in self.member_rows(adapters.QBO_ACCOUNT_MAP_MEMBER)
                           if item["canonical_code"] == row["code"])
            self.assertEqual(mapping["target_emitted"], "false")
            self.assertIn("not emitted", mapping["target_notes"])
        # The exclusion is declared in the limitations file, never left silent.
        limitations = self.member_rows(adapters.MEMBER_LIMITATIONS)
        excluded_codes = [item["code"] for item in non_posting]
        declared = [item for item in limitations if item["status"] == "excluded and declared"]
        self.assertTrue(declared)
        for code in excluded_codes:
            self.assertTrue(any(code in item["field_or_fact"] for item in declared),
                            f"{code} was left out of the QuickBooks chart without saying so")

    # --- the mapping/limitations report ------------------------------------------
    def test_the_limitations_report_names_every_fact_the_targets_cannot_carry(self):
        limitations = self.member_rows(adapters.MEMBER_LIMITATIONS)
        self.assertTrue(limitations)
        facts = {row["field_or_fact"]: row for row in limitations}
        for wanted in ("journal entry lineage", "reconciliation", "opening balance",
                       "Account Colour", "Void Reason", "Detail Type", "chart hierarchy",
                       "account numbers", "multi-currency", "coverage state",
                       "source evidence", "invoice import layout", "customer import layout",
                       "account type compatibility", "chart subaccount type compatibility",
                       "whole-book migration claim"):
            self.assertTrue(any(wanted in name for name in facts),
                            f"no limitation row mentions {wanted!r}")
        for row in limitations:
            self.assertIn(row["status"], {"text-only", "left empty", "column omitted",
                                          "posted as transactions instead",
                                          "emitted as a Placeholder account",
                                          "not representable", "needs human mapping",
                                          "flattened to top-level accounts",
                                          "partly text-only, partly not representable",
                                          "instruction", "instruction that conflicts with a column",
                                          "refused", "documented, not emitted",
                                          "not representable from canonical facts",
                                          "not verified, not offered", "excluded and declared",
                                          "renamed in the target", "rewritten in the target name",
                                          "not imported",
                                          "verified from the engine documentation; the account "
                                          "CSV import is unverified",
                                          "not applicable and not verified"})
            self.assertTrue(row["reason"].strip())
            self.assertTrue(row["where_the_fact_remains"].strip())
            self.assertTrue(row["source_citation"].strip())
        cited = [row for row in limitations if "https://" in row["source_citation"]]
        self.assertGreaterEqual(len(cited), 12,
                                "each limitation must name the document the layout was read from")
        # The invoice and customer layouts are recorded, and no import file for them exists.
        invoice_rows = [row for row in limitations if "invoice" in row["field_or_fact"]]
        self.assertTrue(invoice_rows)
        for row in invoice_rows:
            self.assertIn(row["status"], {"documented, not emitted", "not verified, not offered",
                                          "not representable from canonical facts", "not imported",
                                          "not representable"})
        self.assertTrue(any(row["status"] == "documented, not emitted"
                            and "invoice import layout" in row["field_or_fact"]
                            for row in invoice_rows),
                        "the GnuCash invoice layout must be recorded without being emitted")
        self.assertNotIn("gnucash/invoices.csv", self.package_members)
        self.assertNotIn("gnucash/customers.csv", self.package_members)
        for name in self.package_members:
            self.assertNotIn("invoice", name.lower())
            self.assertNotIn("customer", name.lower())

    def test_the_manifest_records_the_verified_layout_sources_and_their_review_date(self):
        manifest = self.package["manifest"]
        self.assertEqual(manifest["source_review_date"], adapters.SOURCE_REVIEW_DATE)
        urls = {row["url"] for row in manifest["sources"]}
        self.assertIn("https://code.gnucash.org/wiki/CSV_Import/Export", urls)
        self.assertIn("https://www.gnucash.org/docs/v5/C/gnucash-manual/trans-import.html", urls)
        self.assertIn("https://code.gnucash.org/wiki/Using_GnuCash", urls)
        self.assertTrue(any("L4tQBwbs7_US_en_US" in url for url in urls),
                        "the Intuit journal-entry article must be cited")
        self.assertTrue(any("L9Res1eb1_ROW_en" in url for url in urls),
                        "the Intuit chart-of-accounts article must be cited")
        for source in manifest["sources"]:
            self.assertIn(source["reviewed_on"], adapters.REVIEW_DATES,
                          f"{source['id']} carries a review date this module never reviewed")
            self.assertTrue(source["verifies"].strip())
        # The account-type rule is dated apart from the layouts, and it names the target's
        # own rule rather than an assumption of this adapter.
        hierarchy = [row for row in manifest["sources"]
                     if row["reviewed_on"] == adapters.HIERARCHY_REVIEW_DATE]
        self.assertEqual({row["id"] for row in hierarchy},
                         {"gnucash-engine-account-compatibility", "gnucash-manual-acct-types"})
        self.assertTrue(any("group__Engine.html" in row["url"] for row in hierarchy))
        self.assertTrue(any("acct-types.html" in row["url"] for row in hierarchy))
        rule = manifest["targets"]["gnucash"]["account_type_rule"]
        self.assertEqual(rule["reviewed_on"], adapters.HIERARCHY_REVIEW_DATE)
        self.assertEqual(rule["allowed_parent_categories"], {
            "asset": ["asset", "liability"], "equity": ["equity"],
            "expense": ["expense", "income"], "income": ["expense", "income"],
            "liability": ["asset", "liability"]})
        self.assertEqual(rule["verified_from"],
                         ["gnucash-engine-account-compatibility", "gnucash-manual-acct-types"])
        self.assertEqual(rule["accepted_mixed_type_pairs"],
                         ["asset parent -> liability child",
                          "liability parent -> asset child",
                          "income parent -> expense child",
                          "expense parent -> income child"])
        self.assertIn("A child is not required to match its parent", rule["reason"])
        self.assertIs(rule["account_csv_import_executed_by_this_app"], False)
        self.assertIs(rule["account_csv_import_verified_by_this_app"], False)

    def test_the_account_type_rule_is_declared_and_the_account_import_stays_unverified(self):
        manifest = self.package["manifest"]
        for key in ("gnucash_account_import_executed_by_this_app",
                    "gnucash_account_import_verified_by_this_app"):
            self.assertIs(manifest["claims"][key], False,
                          f"{key} is claimed by a module that never ran an import")
        limitations = self.member_rows(adapters.MEMBER_LIMITATIONS)
        gnucash_row = next(row for row in limitations
                           if "account type compatibility" in row["field_or_fact"])
        self.assertEqual(gnucash_row["target"], "gnucash")
        self.assertEqual(gnucash_row["status"],
                         "verified from the engine documentation; the account CSV import "
                         "is unverified")
        self.assertIn("does not require a child to match its parent", gnucash_row["reason"])
        self.assertIn("was not tested", gnucash_row["reason"])
        self.assertIn("cvs.gnucash.org/docs/STABLE/group__Engine.html",
                      gnucash_row["source_citation"])
        self.assertIn("acct-types.html", gnucash_row["source_citation"])
        self.assertIn("chart_of_accounts.csv category and parent_code",
                      gnucash_row["where_the_fact_remains"])
        qbo_row = next(row for row in limitations
                       if row["field_or_fact"] == "chart subaccount type compatibility")
        self.assertEqual(qbo_row["status"], "not applicable and not verified",
                         "the adapter flattens the QuickBooks chart, so it must not claim a "
                         "subaccount type rule it never read")
        # The README wraps its lines, so the rule is checked as the sentences it states.
        readme = " ".join(
            self.package_members[adapters.MEMBER_README].decode("utf-8").split())
        self.assertIn(adapters.HIERARCHY_REVIEW_DATE, readme)
        self.assertIn("A child is **not** required to match its parent", readme)
        self.assertIn("**refused**: no file is written", readme)
        self.assertIn("so it stays marked unverified", readme)

    # --- duplicate revenue: refused, not warned away ----------------------------
    def test_the_duplicate_revenue_strategies_are_refused_and_write_nothing(self):
        manifest = self.package["manifest"]
        self.assertEqual(manifest["available_migration_strategies"],
                         [adapters.STRATEGY_JOURNAL_ONLY])
        self.assertEqual(sorted(manifest["refused_migration_strategies"]),
                         sorted([adapters.STRATEGY_BOTH, adapters.STRATEGY_INVOICES_ONLY]))
        for refused in (adapters.STRATEGY_BOTH, adapters.STRATEGY_INVOICES_ONLY):
            with self.assertRaises(adapters.AdapterMigrationError) as caught:
                adapters.build_target_adapters(self.built, migration_strategy=refused)
            self.assertIn("refused", str(caught.exception))
            self.assertIn(refused, str(caught.exception))
        with self.assertRaises(adapters.AdapterInputError):
            adapters.build_target_adapters(self.built, migration_strategy="both-sides")
        with self.assertRaises(adapters.AdapterInputError):
            adapters.build_target_adapters(self.built, migration_strategy=17)
        # A refusal is a refusal: the only strategy that builds is the posted ledger.
        built = adapters.build_target_adapters(
            self.built, migration_strategy=adapters.STRATEGY_JOURNAL_ONLY)
        self.assertEqual(built["manifest"]["strategy"]["chosen"],
                         adapters.STRATEGY_JOURNAL_ONLY)
        self.assertFalse(built["manifest"]["strategy"]["refused"])

    def test_the_receipt_postings_an_invoice_import_would_duplicate_are_disclosed(self):
        exposure = self.member_rows(adapters.MEMBER_RECEIPT_EXPOSURE)
        entries = self.archive_entries()
        expected = []
        for entry_id, entry in entries.items():
            refs = json.loads(entry["source_refs"] or "[]")
            kinds = {str(ref.get("kind")) for ref in refs if isinstance(ref, dict)}
            if kinds & set(adapters.RECEIPT_POSTING_SOURCE_KINDS):
                expected.append(entry_id)
        self.assertTrue(expected, "the shared book applies a client payment, so a receipt "
                                  "posting exists to disclose")
        self.assertEqual({row["entry_id"] for row in exposure}, set(expected))
        income_codes = {row["code"] for row in self.archive_rows("chart_of_accounts.csv")
                        if row["category"] == "income"}
        for row in exposure:
            lines = entries[row["entry_id"]]["lines"]
            credited = sum(-int(line["signed_cents"]) for line in lines
                           if line["code"] in income_codes and int(line["signed_cents"]) < 0)
            self.assertEqual(int(row["revenue_credit_cents"]), credited)
            self.assertEqual(int(row["duplicate_if_invoices_imported_cents"]), credited)
            self.assertGreater(credited, 0)
            self.assertEqual(int(row["debit_total_cents"]), int(row["credit_total_cents"]))
        totals = self.package["manifest"]["totals"]
        self.assertEqual(totals["receipt_postings_carried"], len(exposure))
        self.assertEqual(totals["duplicate_if_invoices_imported_cents"],
                         sum(int(row["duplicate_if_invoices_imported_cents"]) for row in exposure))
        self.assertGreater(totals["duplicate_if_invoices_imported_cents"], 0)

    def test_no_import_is_claimed_and_the_readme_says_so(self):
        manifest = self.package["manifest"]
        self.assertTrue(manifest["claims"])
        for key, value in manifest["claims"].items():
            self.assertIs(value, False, f"{key} must never be claimed by this module")
        readme = self.package_members[adapters.MEMBER_README].decode("utf-8")
        self.assertIn(adapters.STRATEGY_JOURNAL_ONLY, readme)
        self.assertIn("refused", readme)
        self.assertIn("No invoice or customer import file is emitted", readme)
        self.assertIn("not verified by this module", readme)
        self.assertIn(str(manifest["totals"]["rendered_debit_cents"]), readme)
        for refused, reason in adapters.REFUSED_MIGRATION_STRATEGIES.items():
            self.assertIn(refused, readme)
            self.assertIn(reason[:40], readme)
        # The adapter never turns a stated target fact into a claim.
        reported = adapters.build_target_adapters(
            self.built, target_environment={"gnucash": {"version": "5.17"}})
        facts = reported["manifest"]["target_environment"]["facts"]
        self.assertEqual(facts["gnucash"]["version"], "5.17")
        self.assertEqual(reported["manifest"]["target_environment"]["reported_by"],
                         "the caller that requested these adapters")
        for key, value in reported["manifest"]["claims"].items():
            self.assertIs(value, False)
        with self.assertRaises(adapters.AdapterInputError):
            adapters.build_target_adapters(self.built, target_environment={"gnucash": "5.17"})

    def test_the_plan_previews_the_same_totals_without_writing_bytes(self):
        plan = adapters.build_adapter_plan(self.built)
        self.assertNotIn("bytes", plan)
        self.assertNotIn("members", plan)
        self.assertEqual(plan["totals"], self.package["manifest"]["totals"])
        self.assertEqual({row["path"] for row in plan["files"]},
                         set(self.package["member_order"]))
        self.assertEqual(plan["strategy"]["chosen"], adapters.STRATEGY_JOURNAL_ONLY)
        self.assertEqual(sorted(plan["refused_migration_strategies"]),
                         sorted([adapters.STRATEGY_BOTH, adapters.STRATEGY_INVOICES_ONLY]))
        self.assertEqual(plan["invoice_customer_feasibility"]["status"],
                         "documented, not offered")
        self.assertFalse(plan["invoice_customer_feasibility"]["quickbooks_invoice_layout_verified"])
        self.assertTrue(plan["gnucash_blocks"])
        self.assertTrue(plan["account_mapping"]["gnucash"])
        self.assertEqual(len(plan["limitation_rows"]),
                         self.package["manifest"]["limitation_rows"])
        with self.assertRaises(adapters.AdapterMigrationError):
            adapters.build_adapter_plan(self.built, migration_strategy=adapters.STRATEGY_BOTH)


# ---------------------------------------------------------------------------
# The owner path: authenticated, and bound to the owner's own signed preview.
# ---------------------------------------------------------------------------


class AdapterPageFormMixin:
    """The adapter page's own form, read the way a browser submits it: its scope, its
    attachment decisions, and the signed preview the page issued. Shared so a refusal test
    cannot drift from the form the page really renders."""

    def token_from(self, response) -> str:
        match = re.search(r'name="token" value="([^"]+)"', response.content.decode())
        self.assertIsNotNone(match, "the adapter preview page must carry its signed approval")
        return match.group(1)

    def digest_from(self, response) -> str:
        match = re.search(r"Selection digest: <code>([0-9a-f]{64})</code>",
                          response.content.decode())
        self.assertIsNotNone(match, "the page must show the digest it signs")
        return match.group(1)

    def build_fields(self, response, **extra) -> dict:
        """The fields the page's own form would submit: its scope, its decisions, and
        its signed approval."""
        fields = {"package": "business", "start": APRIL_START.isoformat(),
                  "end": MAY_END.isoformat(), "token": self.token_from(response),
                  "migration_strategy": adapters.STRATEGY_JOURNAL_ONLY,
                  "acknowledge_omissions": "1"}
        for attachment_id, choice in re.findall(
                r'name="attachment-([^"]+)"\s+value="(include|exclude)"',
                response.content.decode()):
            fields[f"attachment-{attachment_id}"] = choice
        fields.update(extra)
        return fields

    def messages_of(self, response) -> str:
        from django.contrib.messages import get_messages
        return " | ".join(message.message for message in get_messages(response.wsgi_request))


class AdapterPageTests(MultiSplitAdapterBook, AdapterPageFormMixin):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(username="synthetic-owner",
                                             password="synthetic-password")
        self.client.force_login(self.owner)

    def test_the_export_page_links_to_the_adapter_preview_and_the_adapter_page_links_back(self):
        """Discoverability, without a shortcut: the export preview offers the adapter preview,
        the adapter page offers the canonical export, and neither link carries an approval, a
        token or a build."""
        business_page = self.client.get("/export/archive/?" + APRIL_MAY_QUERY)
        body = business_page.content.decode()
        self.assertIn("/export/adapters/?package=business", body)
        # The link carries the same scope the export preview is showing, so the adapter
        # preview the owner lands on names the same selection (it re-signs its own token).
        self.assertIn("?package=business&amp;start=2026-04-01&amp;end=2026-05-31", body)
        self.assertIn("Preview the target adapters for this selection", body)
        self.assertIn("its own approval", body)
        adapter_page = self.client.get("/export/adapters/?" + APRIL_MAY_QUERY)
        self.assertIn("/export/archive/?start=", adapter_page.content.decode())
        # The personal register keeps its own preview page and gets no adapter route at all.
        personal_page = self.client.get("/export/archive/?package=personal&" + APRIL_MAY_QUERY)
        personal_body = personal_page.content.decode()
        self.assertNotIn("/export/adapters/?package=personal", personal_body)
        self.assertIn("no target adapters", personal_body)

    def test_pages_are_login_gated_and_the_build_is_post_only(self):
        self.client.logout()
        response = self.client.get("/export/adapters/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])
        self.assertEqual(self.client.post("/export/adapters/build/", {}).status_code, 302)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get("/export/adapters/build/").status_code, 405)
        self.assertEqual(self.client.post("/export/adapters/", {}).status_code, 405)

    def test_the_page_shows_the_contract_the_refusals_and_the_missing_claims(self):
        preview = self.client.get("/export/adapters/?" + APRIL_MAY_QUERY)
        body = preview.content.decode()
        self.assertIn("Migration strategy", body)
        self.assertIn(adapters.STRATEGY_JOURNAL_ONLY, body)
        for refused, reason in adapters.REFUSED_MIGRATION_STRATEGIES.items():
            self.assertIn(refused, body)
            self.assertIn(reason[:40], body)
        self.assertIn("duplicate_revenue_exposure.csv", body)
        self.assertIn(adapters.GNUCASH_TRANSACTIONS_MEMBER, body)
        self.assertIn(adapters.QBO_JOURNALS_MEMBER, body)
        self.assertIn("documented, not offered", body)
        self.assertIn("No invoice or customer import file is emitted", body)
        self.assertIn("No QuickBooks invoice layout was verified", body)
        for key in adapters.ADAPTER_CLAIMS:
            self.assertIn(key, body)
        self.assertIn("gnucash_import_verified_by_this_app: False", body)
        self.assertIn(adapters.SOURCE_REVIEW_DATE, body)
        self.assertIn("https://code.gnucash.org/wiki/CSV_Import/Export", body)
        self.assertIn("L4tQBwbs7_US_en_US", body)
        # The account-tree rule the build enforces is stated before the owner approves, so a
        # refusal is something they can act on in the chart, not only an error after a build.
        self.assertIn("GnuCash account types in the tree", body)
        self.assertIn(adapters.HIERARCHY_REVIEW_DATE, body)
        self.assertIn("Accepted mixed-type nestings", body)
        self.assertIn("stays marked unverified", body)
        self.assertIn("group__Engine.html", body)
        self.assertIn("acct-types.html", body)
        # The digest the page shows is the digest of the archive the build rebuilds:
        # what the owner reads and what the owner approves are the same selection.
        digest = self.digest_from(preview)
        self.assertEqual(len(digest), 64)
        built = self.client.post("/export/adapters/build/", self.build_fields(preview))
        self.assertEqual(built["Content-Type"], "application/zip")
        self.assertEqual(built["X-Adapter-Archive-Selection-Digest"], digest,
                         "the page signed a different selection than the one it built")

    def test_the_build_is_refused_without_the_owner_s_own_signed_preview(self):
        response = self.client.post("/export/adapters/build/", {
            "package": "business", "start": APRIL_START.isoformat(),
            "end": MAY_END.isoformat(), "migration_strategy": "journal-only",
            "acknowledge_omissions": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.get("Content-Type"), "application/zip")
        self.assertIn("not valid", self.messages_of(response))
        self.assertIn("archive you approved", self.messages_of(response))
        # Another user's token is not this user's approval.
        preview = self.client.get("/export/adapters/?" + APRIL_MAY_QUERY)
        token = self.token_from(preview)
        other = User.objects.create_user(username="other-owner", password="synthetic-password")
        self.client.force_login(other)
        stolen = self.client.post("/export/adapters/build/", self.build_fields(preview))
        self.assertNotEqual(stolen.get("Content-Type"), "application/zip")
        self.assertIn("not valid", self.messages_of(stolen))
        self.client.force_login(self.owner)
        # A token that names a different date range than the form is refused: one
        # approval cannot be spent on another window.
        forged = signing.dumps({
            "v": adapter_views.TOKEN_VERSION, "action": adapter_views.ACTION_PREVIEW,
            "package": "business", "actor": "synthetic-owner", "token_id": "forged",
            "issued_at": timezone.now().isoformat(),
            "selection_digest": self.digest_from(preview),
            "economic_window": {"start": "2026-03-01", "end": "2026-03-31", "days": 31},
            "generation_time": "2026-06-01T12:00:00+00:00",
            "knowledge_as_of": None, "omissions": 0},
            salt=adapter_views.ADAPTER_SIGNER_SALT)
        refused = self.client.post("/export/adapters/build/",
                                   self.build_fields(preview, token=forged))
        self.assertNotEqual(refused.get("Content-Type"), "application/zip")
        self.assertIn("different date range", self.messages_of(refused))

    def test_the_build_produces_the_adapter_package_for_the_approved_selection(self):
        preview = self.client.get("/export/adapters/?" + APRIL_MAY_QUERY)
        digest = self.digest_from(preview)
        response = self.client.post("/export/adapters/build/", self.build_fields(preview))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertEqual(response["X-Adapter-Version"], adapters.ADAPTER_VERSION)
        self.assertEqual(response["X-Adapter-Archive-Selection-Digest"], digest)
        body = b"".join(response.streaming_content)
        with zipfile.ZipFile(io.BytesIO(body)) as package:
            self.assertEqual(sorted(package.namelist()), sorted(ADAPTER_MEMBERS))
            manifest = json.loads(package.read(adapters.MEMBER_MANIFEST).decode("utf-8"))
        self.assertEqual(manifest["archive"]["selection_digest"], digest)
        self.assertEqual(manifest["archive"]["approval"]["approved_by"], "synthetic-owner")
        self.assertEqual(manifest["strategy"]["chosen"], adapters.STRATEGY_JOURNAL_ONLY)
        self.assertTrue(manifest["totals"]["entries"] > 0)
        self.assertIn("books-target-adapters", response["Content-Disposition"])
        self.assertIn("Built", self.messages_of(response))
        self.assertIn("No invoice or customer file was emitted", self.messages_of(response))

    def test_a_refused_migration_strategy_builds_nothing(self):
        preview = self.client.get("/export/adapters/?" + APRIL_MAY_QUERY)
        for refused in (adapters.STRATEGY_BOTH, adapters.STRATEGY_INVOICES_ONLY):
            response = self.client.post("/export/adapters/build/",
                                        self.build_fields(preview, migration_strategy=refused))
            self.assertNotEqual(response.get("Content-Type"), "application/zip")
            messages = self.messages_of(response)
            self.assertIn("refused", messages)
            self.assertIn(refused, messages)
        accepted = self.client.post("/export/adapters/build/", self.build_fields(preview))
        self.assertEqual(accepted.get("Content-Type"), "application/zip")

    def test_the_personal_register_package_has_no_adapters(self):
        preview = self.client.get("/export/adapters/?" + APRIL_MAY_QUERY)
        response = self.client.post("/export/adapters/build/",
                                    self.build_fields(preview, package="personal"))
        self.assertNotEqual(response.get("Content-Type"), "application/zip")
        messages = self.messages_of(response)
        self.assertIn("has no target adapters", messages)
        self.assertIn("V1_PORTABILITY", messages)

    def test_adapters_are_refused_when_the_books_changed_after_the_preview(self):
        preview = self.client.get("/export/adapters/?" + APRIL_MAY_QUERY)
        fields = self.build_fields(preview)
        # A new posted fact after the preview: the archive this approval covers no
        # longer exists, so nothing is built.
        self.movement(self.bank, 7700, on=APRIL_START,
                      description="Synthetic row added after the adapter preview")
        response = self.client.post("/export/adapters/build/", fields)
        self.assertNotEqual(response.get("Content-Type"), "application/zip")
        messages = self.messages_of(response)
        self.assertIn("changed after that preview", messages)
        self.assertIn("Nothing was built", messages)

    def test_the_adapter_path_writes_nothing_to_the_books_or_to_storage(self):
        before = {model: model.objects.count() for model in (
            JournalEntry, ExpenseCapture, Invoice, ClientPayment, StatementImport,
            StatementMovement, LedgerAccount)}
        files_before = sorted(os.listdir(str(settings.DATA_DIR)))
        preview = self.client.get("/export/adapters/?" + APRIL_MAY_QUERY)
        response = self.client.post("/export/adapters/build/", self.build_fields(preview))
        self.assertEqual(response.get("Content-Type"), "application/zip")
        b"".join(response.streaming_content)
        self.assertEqual({model: model.objects.count() for model in before}, before)
        self.assertEqual(sorted(os.listdir(str(settings.DATA_DIR))), files_before)


# ---------------------------------------------------------------------------
# Canonical chart variants: the account tree, checked against the layout functions.
#
# The accepted chart is flat, so a defect in parent handling is invisible in the shared
# book. These rows are the shapes the archive can carry (chart_of_accounts.csv has a
# parent_code column) written exactly as the adapter reads them: CSV strings, with
# posting_allowed as "true"/"false".
# ---------------------------------------------------------------------------


def chart_row(code: str, label: str, category: str, role: str, *, parent_code: str = "",
              posting_allowed: str = "true", currency: str = "USD") -> dict:
    """One ``chart_of_accounts.csv`` row as the adapter receives it."""
    return {"code": code, "label": label, "category": category, "role": role,
            "currency": currency, "parent_code": parent_code, "source_account_id": "",
            "is_active": "true", "posting_allowed": posting_allowed}


def journal_entry(entry_id: str, lines: list, *, reason: str = "Synthetic purchase",
                  economic_date: str = "2026-05-12", currency: str = "USD") -> tuple:
    """One archive entry with its lines, in the shape ``_journal`` produces."""
    entry = {"entry_id": entry_id, "economic_date": economic_date, "currency": currency,
             "reason": reason, "entry_type": "normal", "band": "period",
             "status": "posted", "source_refs": "", "lines": []}
    for index, (code, label, signed) in enumerate(lines, start=1):
        entry["lines"].append({"line_id": f"{entry_id}-{index}", "entry_id": entry_id,
                               "code": code, "label": label, "signed_cents": str(signed),
                               "amount_cents": str(abs(signed)),
                               "direction": "debit" if signed > 0 else "credit",
                               "memo": ""})
    return entry_id, entry


# A three-level canonical chain, a two-level chain under a second root, a label used
# twice under one parent, a label that collides with the accepted chart's own "Travel",
# and a non-posting canonical parent with a posting-eligible child.
VARIANT_CHART = [
    chart_row("9010", "Office Costs", "expense", "expense"),
    chart_row("9011", "Software", "expense", "expense", parent_code="9010"),
    chart_row("9012", "Subscriptions", "expense", "expense", parent_code="9011"),
    chart_row("9020", "Consulting", "expense", "expense", parent_code="9010"),
    chart_row("9021", "Consulting", "expense", "expense", parent_code="9010"),
    chart_row("5040", "Travel", "expense", "expense"),
    chart_row("9030", "Travel", "expense", "expense"),
    chart_row("9031", "Airfare", "expense", "expense", parent_code="9030"),
    chart_row("9040", "Report Views", "expense", "expense", posting_allowed="false"),
    chart_row("9041", "Report View Detail", "expense", "expense", parent_code="9040"),
    chart_row("9100", "Card Holding", "liability", "liability_card"),
    chart_row("9101", "Card Charges", "liability", "liability_card", parent_code="9100"),
]

DEEP_NAME = "Expenses:Office Costs:Software:Subscriptions"


def variant_layout(chart: list) -> tuple:
    """Paths, unique names and the GnuCash account file for one chart variant."""
    paths = adapters._account_paths(chart)
    names = adapters._unique_names(chart, paths, ":")
    return paths, names, adapters._gnucash_account_rows(chart, paths, names)


class ChartVariantLayoutTests(unittest.TestCase):
    """The account-tree invariants, measured on canonical chart variants.

    Each test is the failure mode independent review named: a canonical parent looked up as
    if it were a category root, a parent written twice (once as a canonical account and once
    as an adapter grouping account), an account whose two name columns disagree, and a
    hierarchy the archive does not actually describe.
    """

    def setUp(self):
        self.paths, self.names, self.rows = variant_layout(VARIANT_CHART)

    def code_rows(self) -> dict:
        return {row["Account Code"]: row for row in self.rows if row["Account Code"]}

    def test_a_canonical_parent_arrives_as_the_tree_the_archive_describes(self):
        self.assertEqual(self.names["9010"], "Expenses:Office Costs")
        self.assertEqual(self.names["9011"], "Expenses:Office Costs:Software")
        self.assertEqual(self.names["9012"], DEEP_NAME)
        self.assertEqual(self.names["9100"], "Liabilities:Card Holding")
        self.assertEqual(self.names["9101"], "Liabilities:Card Holding:Card Charges")

    def test_a_canonical_parent_is_emitted_once_with_its_own_code(self):
        codes = self.code_rows()
        self.assertEqual(sorted(codes), sorted(row["code"] for row in VARIANT_CHART),
                         "every canonical account is emitted, and only once")
        for row in VARIANT_CHART:
            target = codes[row["code"]]
            self.assertEqual(target["Full Account Name"], self.names[row["code"]])
            self.assertEqual(target["Account Code"], row["code"])
        # A canonical parent is never also written as an adapter grouping account.
        grouping = [row for row in self.rows if not row["Account Code"]]
        canonical_names = {self.names[row["code"]] for row in VARIANT_CHART}
        canonical_leaves = {adapters._leaf_name(row) for row in VARIANT_CHART}
        for row in grouping:
            self.assertIn(row["Full Account Name"],
                          {name for name, _type in adapters.GNUCASH_CATEGORY_ROOTS.values()},
                          "a grouping account must be a category root, not a canonical "
                          "account the archive already exports")
            self.assertNotIn(row["Full Account Name"], canonical_names)
            self.assertNotIn(row["Full Account Name"], canonical_leaves)
        self.assertEqual([row["Full Account Name"] for row in grouping],
                         ["Liabilities", "Expenses"],
                         "only the roots an exported account actually sits under are "
                         "created, in the order the file writes them")
        self.assertEqual(adapters._created_grouping_accounts(VARIANT_CHART, self.paths),
                         ["Liabilities", "Expenses"],
                         "the manifest must not claim a canonical parent as adapter-created")

    def test_a_parent_is_written_before_the_accounts_below_it(self):
        order = {row["Account Code"]: index for index, row in enumerate(self.rows)
                 if row["Account Code"]}
        for row in VARIANT_CHART:
            parent = row["parent_code"]
            if not parent:
                continue
            self.assertLess(order[parent], order[row["code"]],
                            f"{row['code']} is written before its canonical parent "
                            f"{parent}: GnuCash builds the tree from Full Account Name, "
                            "and an account written below a parent that has not arrived "
                            "yet is a wrongly placed account")
        for name, _type in adapters.GNUCASH_CATEGORY_ROOTS.values():
            roots = [index for index, row in enumerate(self.rows)
                     if row["Full Account Name"] == name and not row["Account Code"]]
            if roots:
                self.assertLess(roots[0], min(order.values()),
                                "a grouping root precedes every canonical account")

    def test_both_name_columns_hold_the_same_unique_name(self):
        for row in self.rows:
            self.assertEqual(row["Account Name"], row["Full Account Name"].split(":")[-1],
                             f"{row['Full Account Name']!r} names itself two different "
                             "ways in one file")
        codes = self.code_rows()
        # A disambiguated account is disambiguated in both columns, not only in the full name.
        self.assertEqual(codes["9021"]["Account Name"], "Consulting 9021")
        self.assertEqual(codes["9021"]["Full Account Name"],
                         "Expenses:Office Costs:Consulting 9021")
        self.assertEqual(codes["9030"]["Account Name"], "Travel 9030")
        # The names of the accounts below a renamed parent move with it.
        self.assertEqual(codes["9031"]["Full Account Name"], "Expenses:Travel 9030:Airfare")
        self.assertEqual(codes["9031"]["Account Name"], "Airfare")
        self.assertEqual(codes["9031"]["Notes"].count("canonical parent 9030"), 1)
        self.assertIn("Expenses:Travel 9030", codes["9031"]["Notes"],
                      "the account's own note must name the parent tree it sits in")
        # Every name in the file is used once, so no two ledger accounts merge.
        names_in_file = [row["Full Account Name"] for row in self.rows]
        self.assertEqual(len(names_in_file), len(set(names_in_file)),
                         "two accounts share a target name and would merge their balances")

    def test_colliding_labels_under_one_parent_are_kept_apart(self):
        codes = self.code_rows()
        self.assertEqual(codes["9020"]["Full Account Name"],
                         "Expenses:Office Costs:Consulting")
        self.assertEqual(codes["9021"]["Full Account Name"],
                         "Expenses:Office Costs:Consulting 9021")
        self.assertNotEqual(codes["9020"]["Account Name"], codes["9021"]["Account Name"])
        self.assertEqual(self.names["_collisions"], ["9021", "9030"])

    def test_a_canonical_parent_is_not_reported_as_adapter_created(self):
        mapping = adapters._mapping_rows("gnucash", VARIANT_CHART, self.paths, self.names,
                                         adapters._flat_names(VARIANT_CHART))
        by_code = {row["canonical_code"]: row for row in mapping}
        deep = by_code["9012"]
        self.assertEqual(deep["canonical_parent_code"], "9011")
        self.assertEqual(deep["target_account_name"], DEEP_NAME)
        self.assertIn("canonical parents emitted as their own accounts with their own "
                      "codes: 9011, 9010", deep["target_notes"])
        self.assertIn("category grouping account the adapter created for it: Expenses",
                      deep["target_notes"])
        self.assertIn("Only the category root is created by the adapter.",
                      deep["target_notes"])
        self.assertNotIn("grouping accounts the adapter created for it: Office Costs",
                         deep["target_notes"],
                         "the mapping report claimed a real ledger account was invented")
        top = by_code["9010"]
        self.assertIn("category grouping account the adapter created for it: Expenses",
                      top["target_notes"])
        self.assertNotIn("canonical parents emitted", top["target_notes"])

    def test_a_non_posting_canonical_parent_is_a_placeholder_parent(self):
        codes = self.code_rows()
        self.assertEqual(codes["9040"]["Placeholder"], "TRUE")
        self.assertIn("no posting-eligible lines", codes["9040"]["Notes"])
        self.assertEqual(codes["9041"]["Placeholder"], "FALSE")
        self.assertEqual(codes["9041"]["Full Account Name"],
                         "Expenses:Report Views:Report View Detail")
        qbo = adapters._qbo_account_rows(VARIANT_CHART, adapters._flat_names(VARIANT_CHART))
        self.assertNotIn("9040", {row["Number"] for row in qbo})
        self.assertIn("9041", {row["Number"] for row in qbo},
                      "the child is still emitted: QuickBooks has no tree, and the "
                      "flattening is declared in the limitations file")

    def test_a_parent_cycle_is_refused_instead_of_a_hierarchy_invented(self):
        cycled = [chart_row("9050", "Loop A", "expense", "expense", parent_code="9051"),
                  chart_row("9051", "Loop B", "expense", "expense", parent_code="9050")]
        with self.assertRaises(adapters.AdapterLayoutError) as caught:
            adapters._account_paths(cycled)
        self.assertIn("cycle", str(caught.exception))
        hand_built = {row["code"]: ["Expenses", adapters._leaf_name(row)] for row in cycled}
        with self.assertRaises(adapters.AdapterLayoutError) as caught:
            adapters._unique_names(cycled, hand_built, ":")
        self.assertIn("cycle", str(caught.exception))
        with self.assertRaises(adapters.AdapterLayoutError) as caught:
            adapters._gnucash_account_rows(cycled, hand_built,
                                           {row["code"]: row["code"] for row in cycled})
        self.assertIn("cycle", str(caught.exception))

    def test_a_parent_the_archive_does_not_export_is_refused(self):
        orphaned = [chart_row("9060", "Orphan", "expense", "expense", parent_code="9999")]
        with self.assertRaises(adapters.AdapterLayoutError) as caught:
            adapters._account_paths(orphaned)
        self.assertIn("9999", str(caught.exception))
        self.assertIn("invent a parent", str(caught.exception))
        hand_built = {"9060": ["Expenses", "Orphan"]}
        with self.assertRaises(adapters.AdapterLayoutError) as caught:
            adapters._unique_names(orphaned, hand_built, ":")
        self.assertIn("9999", str(caught.exception))
        with self.assertRaises(adapters.AdapterLayoutError) as caught:
            adapters._gnucash_account_rows(orphaned, hand_built, {"9060": "Expenses:Orphan"})
        self.assertIn("invent a parent", str(caught.exception))

    def test_a_transaction_names_the_account_the_account_file_creates(self):
        entries = dict([
            journal_entry("900", [("9012", "Subscriptions", 4500),
                                  ("9101", "Card Charges", -4500)]),
            journal_entry("901", [("9021", "Consulting", 2000),
                                  ("9101", "Card Charges", -2000)]),
        ])
        rows, blocks = adapters._gnucash_transaction_rows(entries, self.names)
        self.assertEqual(len(rows), 4)
        by_account = {row["Full Account Name"]: row for row in rows}
        self.assertIn(DEEP_NAME, by_account,
                      "a split on a deep canonical account must name the whole tree")
        self.assertEqual(by_account[DEEP_NAME]["Account Name"], "Subscriptions")
        deep_row = self.code_rows()["9012"]
        self.assertEqual(by_account[DEEP_NAME]["Account Name"], deep_row["Account Name"],
                         "the transaction file and the account file gave one account two "
                         "names")
        self.assertEqual(by_account["Expenses:Office Costs:Consulting 9021"]["Account Name"],
                         "Consulting 9021")
        self.assertEqual([block["transaction_id"] for block in blocks],
                         ["JE-900", "JE-901"])

    def test_a_line_into_an_account_the_chart_does_not_export_is_refused(self):
        entries = dict([journal_entry("902", [("9999", "Absent", 100),
                                              ("9101", "Card Charges", -100)])])
        with self.assertRaises(adapters.AdapterLayoutError) as caught:
            adapters._gnucash_transaction_rows(entries, self.names)
        self.assertIn("9999", str(caught.exception))
        self.assertIn("chart_of_accounts.csv", str(caught.exception))


# ---------------------------------------------------------------------------
# The target's own account-type rule: which nestings the GnuCash tree can hold.
#
# GnuCash names this rule in its engine — xaccParentAccountTypesCompatibleWith(child_type)
# and xaccAccountTypesCompatible(parent_type, child_type) — and the manual states the same
# rule as the account types a parent account offers a new child. It is *not* "a child must
# match its parent", so the rule is tested in both directions: the legal mixed-type nestings
# must survive the adapter with each account keeping its own canonical type, and only a pair
# the target's table rejects may stop a build.
# ---------------------------------------------------------------------------

CATEGORY_ROLE = {"asset": "asset_cash", "liability": "liability_card",
                 "equity": "equity_contribution", "income": "income_service",
                 "expense": "expense"}

#: Legal in the target: an Asset child under a Liability parent, an Income child under an
#: Expense parent, and an Expense child under that Income account.
MIXED_FAMILY_CHART = [
    chart_row("9300", "Card Holding", "liability", CATEGORY_ROLE["liability"]),
    chart_row("9301", "Card Rebate", "asset", CATEGORY_ROLE["asset"], parent_code="9300"),
    chart_row("9310", "Office Costs", "expense", CATEGORY_ROLE["expense"]),
    chart_row("9311", "Rebates Received", "income", CATEGORY_ROLE["income"], parent_code="9310"),
    chart_row("9312", "Rebate Software", "expense", CATEGORY_ROLE["expense"], parent_code="9311"),
]

#: A chain whose only problem is its last edge: expense &rarr; income is legal, income &rarr;
#: liability is not.
BAD_EDGE_CHART = [
    chart_row("9500", "Office Costs", "expense", CATEGORY_ROLE["expense"]),
    chart_row("9501", "Rebates Received", "income", CATEGORY_ROLE["income"], parent_code="9500"),
    chart_row("9502", "Rebate Holding", "liability", CATEGORY_ROLE["liability"],
              parent_code="9501"),
]

#: Every (parent category, child category) pair outside the target's table, for the five types
#: this adapter emits: 25 pairs less the 9 it accepts.
REJECTED_TYPE_PAIRS = (
    ("asset", "expense"), ("asset", "income"), ("asset", "equity"),
    ("liability", "expense"), ("liability", "income"), ("liability", "equity"),
    ("income", "asset"), ("income", "liability"), ("income", "equity"),
    ("expense", "asset"), ("expense", "liability"), ("expense", "equity"),
    ("equity", "asset"), ("equity", "liability"), ("equity", "income"), ("equity", "expense"),
)


def pair_chart(parent_category: str, child_category: str) -> list:
    """A two-account chart: one top-level account and one nested account of another category."""
    return [chart_row("9400", "Holder", parent_category, CATEGORY_ROLE[parent_category]),
            chart_row("9401", "Nested", child_category, CATEGORY_ROLE[child_category],
                      parent_code="9400")]


class AccountTypeHierarchyTests(unittest.TestCase):
    """The refusal is the target's rule, read from the target, and it is enforced in both
    directions: legal mixed types are emitted, illegal pairs refuse."""

    def test_the_table_is_the_rule_the_adapter_cites_and_it_is_not_same_type_only(self):
        self.assertEqual(sorted(adapters.GNUCASH_ALLOWED_PARENT_CATEGORIES),
                         ["asset", "equity", "expense", "income", "liability"])
        # An Asset or Liability child accepts an Asset or Liability parent. The engine's own
        # list is wider — Bank, Cash, Credit Card, Stock, Mutual Fund, Currency, A/P, A/R —
        # and this adapter emits none of those, so the narrower table is what it enforces.
        self.assertEqual(adapters.GNUCASH_ALLOWED_PARENT_CATEGORIES["asset"],
                         frozenset({"asset", "liability"}))
        self.assertEqual(adapters.GNUCASH_ALLOWED_PARENT_CATEGORIES["liability"],
                         frozenset({"asset", "liability"}))
        # An Income or Expense child accepts an Income or Expense parent.
        self.assertEqual(adapters.GNUCASH_ALLOWED_PARENT_CATEGORIES["income"],
                         frozenset({"income", "expense"}))
        self.assertEqual(adapters.GNUCASH_ALLOWED_PARENT_CATEGORIES["expense"],
                         frozenset({"income", "expense"}))
        # An Equity child accepts only an Equity parent.
        self.assertEqual(adapters.GNUCASH_ALLOWED_PARENT_CATEGORIES["equity"],
                         frozenset({"equity"}))
        # Read from the parent side, the manual's list says the same thing: a pair is legal in
        # one direction exactly when the reverse pair is legal for these five types.
        categories = sorted(adapters.GNUCASH_ALLOWED_PARENT_CATEGORIES)
        for parent in categories:
            for child in categories:
                self.assertEqual(
                    parent in adapters.GNUCASH_ALLOWED_PARENT_CATEGORIES[child],
                    child in adapters.GNUCASH_ALLOWED_PARENT_CATEGORIES[parent],
                    f"{child} under {parent} and {parent} under {child} cannot disagree")
        # 25 pairs, 9 legal, 16 refused: the accepted mixed pairs are named, not implied.
        self.assertEqual(len(REJECTED_TYPE_PAIRS), 16)
        for parent, child in REJECTED_TYPE_PAIRS:
            self.assertNotIn(parent, adapters.GNUCASH_ALLOWED_PARENT_CATEGORIES[child])
        for parent, child in adapters.GNUCASH_ACCEPTED_MIXED_TYPES:
            self.assertIn(parent, adapters.GNUCASH_ALLOWED_PARENT_CATEGORIES[child])
        self.assertEqual(sorted(adapters.GNUCASH_ACCEPTED_MIXED_TYPES),
                         [("asset", "liability"), ("expense", "income"),
                          ("income", "expense"), ("liability", "asset")])

    def test_a_supported_mixed_type_nesting_keeps_each_account_s_own_type(self):
        paths, names, rows = variant_layout(MIXED_FAMILY_CHART)
        codes = {row["Account Code"]: row for row in rows if row["Account Code"]}
        self.assertEqual(codes["9300"]["Type"], "Liability")
        self.assertEqual(codes["9301"]["Type"], "Asset",
                         "an Asset child under a Liability parent is legal in the target, so "
                         "the adapter must not re-type it to make the tree look uniform")
        self.assertEqual(codes["9301"]["Full Account Name"],
                         "Liabilities:Card Holding:Card Rebate")
        self.assertEqual(codes["9311"]["Type"], "Income")
        self.assertEqual(codes["9311"]["Full Account Name"],
                         "Expenses:Office Costs:Rebates Received")
        self.assertEqual(codes["9312"]["Type"], "Expense")
        self.assertEqual(codes["9312"]["Full Account Name"],
                         "Expenses:Office Costs:Rebates Received:Rebate Software")
        grouping = [row for row in rows if not row["Account Code"]]
        self.assertEqual([(row["Full Account Name"], row["Type"]) for row in grouping],
                         [("Liabilities", "Liability"), ("Expenses", "Expense")],
                         "the grouping root follows the top-level account it stands under")
        mapping = {row["canonical_code"]: row for row in
                   adapters._mapping_rows("gnucash", MIXED_FAMILY_CHART, paths, names,
                                          adapters._flat_names(MIXED_FAMILY_CHART))}
        self.assertEqual(mapping["9301"]["target_type"], "Asset")
        self.assertEqual(mapping["9301"]["canonical_parent_code"], "9300")
        self.assertEqual(adapters._account_type_conflicts(MIXED_FAMILY_CHART), [])

    def test_every_pair_the_target_accepts_is_accepted_by_the_hierarchy_functions(self):
        for parent_category, child_category in adapters.GNUCASH_ACCEPTED_MIXED_TYPES:
            with self.subTest(pair=(parent_category, child_category)):
                chart = pair_chart(parent_category, child_category)
                paths = adapters._account_paths(chart)
                names = adapters._unique_names(chart, paths, ":")
                rows = adapters._gnucash_account_rows(chart, paths, names)
                codes = {row["Account Code"]: row for row in rows if row["Account Code"]}
                self.assertEqual(codes["9400"]["Type"],
                                 adapters.GNUCASH_ACCOUNT_TYPES[parent_category])
                self.assertEqual(codes["9401"]["Type"],
                                 adapters.GNUCASH_ACCOUNT_TYPES[child_category])
                self.assertEqual(codes["9401"]["Full Account Name"],
                                 f"{adapters.GNUCASH_CATEGORY_ROOTS[parent_category][0]}:"
                                 f"Holder:Nested")

    def test_every_pair_the_target_rejects_refuses_and_names_both_accounts(self):
        for parent_category, child_category in REJECTED_TYPE_PAIRS:
            with self.subTest(pair=(parent_category, child_category)):
                chart = pair_chart(parent_category, child_category)
                with self.assertRaises(adapters.AdapterHierarchyError) as caught:
                    adapters._account_paths(chart)
                message = str(caught.exception)
                self.assertIsInstance(caught.exception, adapters.AdapterLayoutError,
                                      "the owner path already refuses an unrenderable layout "
                                      "through AdapterLayoutError")
                self.assertIn("9401", message)
                self.assertIn("9400", message)
                self.assertIn(f"category {child_category}", message)
                self.assertIn(f"category {parent_category}", message)
                self.assertIn(adapters.GNUCASH_ACCOUNT_TYPES[child_category], message)
                self.assertIn(adapters.GNUCASH_ACCOUNT_TYPES[parent_category], message)
                self.assertIn(adapters.HIERARCHY_REVIEW_DATE, message,
                              "a refusal must name the date its rule was read")
                self.assertIn("does not require a child to match its parent", message)
                self.assertIn("Nothing was written", message)
                self.assertIn("canonical archive itself is not refused", message)

    def test_the_account_file_refuses_even_when_a_caller_hands_it_its_own_tree(self):
        """The Type column is written by ``_gnucash_account_rows``, so the rule is re-checked
        there rather than trusted from the caller that built the paths."""
        chart = pair_chart("asset", "expense")
        hand_built = {"9400": ["Assets", "Holder"], "9401": ["Assets", "Holder", "Nested"]}
        names = {"9400": "Assets:Holder", "9401": "Assets:Holder:Nested",
                 "_segments": {"9400": "Holder", "9401": "Nested"}, "_collisions": []}
        with self.assertRaises(adapters.AdapterHierarchyError) as caught:
            adapters._gnucash_account_rows(chart, hand_built, names)
        self.assertIn("9401", str(caught.exception))
        self.assertIn("9400", str(caught.exception))

    def test_a_deep_chain_is_refused_for_the_one_edge_that_changed_family(self):
        conflicts = adapters._account_type_conflicts(BAD_EDGE_CHART)
        self.assertEqual([(parent["code"], child["code"]) for parent, child in conflicts],
                         [("9501", "9502")],
                         "the scan reports direct links only, so a legal edge is not reported")
        with self.assertRaises(adapters.AdapterHierarchyError) as caught:
            adapters._account_paths(BAD_EDGE_CHART)
        message = str(caught.exception)
        self.assertIn("9502", message)
        self.assertIn("9501", message)
        self.assertNotIn("9500", message,
                         "a refusal must name the edge that broke the rule, not the whole chain")

    def test_the_scan_does_not_invent_a_verdict_for_a_chart_it_cannot_read(self):
        """A parent the chart does not export, or a category with no target type, is refused
        by ``_account_paths`` with the message that names the missing fact; the type scan
        stays out of it instead of guessing."""
        orphaned = [chart_row("9600", "Orphan", "expense", "expense", parent_code="9999")]
        self.assertEqual(adapters._account_type_conflicts(orphaned), [])
        with self.assertRaises(adapters.AdapterLayoutError) as caught:
            adapters._account_paths(orphaned)
        self.assertIn("invent a parent", str(caught.exception))
        untyped = [chart_row("9610", "Odd", "trading", "expense"),
                   chart_row("9611", "Child", "expense", "expense", parent_code="9610")]
        self.assertEqual(adapters._account_type_conflicts(untyped), [])
        with self.assertRaises(adapters.AdapterLayoutError) as caught:
            adapters._account_paths(untyped)
        self.assertIn("no target account type", str(caught.exception))
        self.assertNotIsInstance(caught.exception, adapters.AdapterHierarchyError,
                                 "an unknown category is not a parent/child type conflict")


# ---------------------------------------------------------------------------
# The same chart variants through the real archive: an owner's book that nests accounts.
# ---------------------------------------------------------------------------


NESTED_PARENT = "9010"
NESTED_MIDDLE = "9011"
NESTED_LEAF = "9012"
TWIN_LABEL = ("9020", "9021")
RENAMED_PARENT = "9030"
RENAMED_CHILD = "9031"
DEEP_CHARGE_DATE = datetime.date(2026, 5, 20)
DEEP_CHARGE_CENTS = 4500
DEEP_EVENT_KEY = "evt-synthetic-nested-card-charge-1"


class ParentedChartAdapterTests(MultiSplitAdapterBook):
    """The shared M7 book with a nested expense hierarchy added to its chart.

    The accepted starter chart is flat, so the archive's ``parent_code`` column had never
    been exercised end to end. Here the book gains a three-level expense chain, a label
    used twice under one parent, a label that collides with the starter chart's own
    ``5040 Travel``, and a purchase posted into the deepest account through the accepted
    posting adapter. The adapter package must render that as one tree with exactly one
    account per canonical code.
    """

    def setUp(self):
        super().setUp()
        parent = self.add_ledger(NESTED_PARENT, "Office Costs")
        middle = self.add_ledger(NESTED_MIDDLE, "Software", parent=parent)
        self.add_ledger(NESTED_LEAF, "Subscriptions", parent=middle)
        self.add_ledger(TWIN_LABEL[0], "Consulting", parent=parent)
        self.add_ledger(TWIN_LABEL[1], "Consulting", parent=parent)
        renamed = self.add_ledger(RENAMED_PARENT, "Travel")
        self.add_ledger(RENAMED_CHILD, "Airfare", parent=renamed)
        self.deep_charge = ledger_mapping.post_purchase_on_card(
            event_key=DEEP_EVENT_KEY, charge_date=DEEP_CHARGE_DATE,
            card_account=self.card, expense_ledger_code=NESTED_LEAF,
            business_cents=DEEP_CHARGE_CENTS, personal_cents=0,
            actor="synthetic owner",
            reason="Synthetic purchase posted into a nested expense account.",
            source_refs=[{"kind": "reviewed_purchase", "ref": DEEP_EVENT_KEY}])
        self.assertTrue(self.deep_charge.created)
        self.deep_entry_id = str(self.deep_charge.entry_id)
        self.built = self.download()
        self.archive_members = self.members(self.built)
        self.package = adapters.build_target_adapters(self.built)
        self.package_members = self.members(self.package)

    def add_ledger(self, code: str, label: str, parent=None) -> LedgerAccount:
        """One synthetic canonical account, parented exactly as the archive carries it."""
        return LedgerAccount.objects.create(
            code=code, label=label, category="expense", role="expense",
            currency="USD", parent=parent, posting_allowed=True)

    def account_rows(self) -> list:
        return self.rows(self.package_members[adapters.GNUCASH_ACCOUNTS_MEMBER])

    def code_rows(self) -> dict:
        return {row["Account Code"]: row for row in self.account_rows() if row["Account Code"]}

    def archive_chart(self) -> dict:
        return {row["code"]: row for row in self.rows(self.archive_members["chart_of_accounts.csv"])}

    def test_the_archive_carries_the_hierarchy_the_book_has(self):
        chart = self.archive_chart()
        self.assertEqual(chart[NESTED_MIDDLE]["parent_code"], NESTED_PARENT)
        self.assertEqual(chart[NESTED_LEAF]["parent_code"], NESTED_MIDDLE)
        self.assertEqual(chart[RENAMED_CHILD]["parent_code"], RENAMED_PARENT)
        self.assertEqual(chart[NESTED_PARENT]["parent_code"], "")

    def test_the_nested_accounts_arrive_as_one_tree_with_one_account_each(self):
        codes = self.code_rows()
        chart = self.archive_chart()
        self.assertEqual(codes[NESTED_PARENT]["Full Account Name"], "Expenses:Office Costs")
        self.assertEqual(codes[NESTED_MIDDLE]["Full Account Name"],
                         "Expenses:Office Costs:Software")
        self.assertEqual(codes[NESTED_LEAF]["Full Account Name"], DEEP_NAME)
        self.assertEqual(codes[RENAMED_CHILD]["Full Account Name"],
                         "Expenses:Travel 9030:Airfare")
        for code in (NESTED_PARENT, NESTED_MIDDLE, NESTED_LEAF, *TWIN_LABEL,
                     RENAMED_PARENT, RENAMED_CHILD):
            matches = [row for row in self.account_rows() if row["Account Code"] == code]
            self.assertEqual(len(matches), 1,
                             f"canonical account {code} appears {len(matches)} times in "
                             "the GnuCash account file")
            self.assertEqual(matches[0]["Account Name"],
                             matches[0]["Full Account Name"].split(":")[-1])
            self.assertEqual(matches[0]["Description"], chart[code]["label"],
                             "the canonical label is kept in Description even when the "
                             "target name had to be disambiguated")
        names = [row["Full Account Name"] for row in self.account_rows()]
        self.assertEqual(len(names), len(set(names)),
                         "two canonical accounts share one target name")
        order = {row["Account Code"]: index for index, row in enumerate(self.account_rows())
                 if row["Account Code"]}
        for code in (NESTED_MIDDLE, NESTED_LEAF, RENAMED_CHILD):
            parent = self.archive_chart()[code]["parent_code"]
            self.assertLess(order[parent], order[code])

    def test_no_canonical_parent_is_created_as_a_grouping_account(self):
        grouping = [row for row in self.account_rows() if not row["Account Code"]]
        roots = {name for name, _type in adapters.GNUCASH_CATEGORY_ROOTS.values()}
        self.assertEqual({row["Full Account Name"] for row in grouping},
                         {"Assets", "Liabilities", "Equity", "Income", "Expenses"})
        for row in grouping:
            self.assertIn(row["Full Account Name"], roots)
        labels = {row["label"] for row in self.archive_chart().values()}
        for row in grouping:
            self.assertNotIn(row["Full Account Name"], labels,
                             f"{row['Full Account Name']} is a real ledger account in this "
                             "book; the adapter must not also create it as a grouping account")
        created = self.package["manifest"]["targets"]["gnucash"]["created_grouping_accounts"]
        self.assertEqual(created, ["Assets", "Liabilities", "Equity", "Income", "Expenses"])
        self.assertTrue(set(created) <= roots)

    def test_the_purchase_into_the_nested_account_names_the_account_the_chart_creates(self):
        transactions = self.rows(self.package_members[adapters.GNUCASH_TRANSACTIONS_MEMBER])
        block = [row for row in transactions
                 if row["Transaction ID"] == f"JE-{self.deep_entry_id}"]
        self.assertEqual(len(block), 2, "the nested purchase posts two splits")
        expense_line = next(row for row in block if row["Full Account Name"] == DEEP_NAME)
        self.assertEqual(expense_line["Account Name"], "Subscriptions")
        self.assertEqual(self.code_rows()[NESTED_LEAF]["Account Name"],
                         expense_line["Account Name"],
                         "the account file and the transaction file named one account "
                         "differently")
        self.assertEqual(cents_of(expense_line["Amount Num"]), DEEP_CHARGE_CENTS)
        self.assertEqual({row["Full Account Name"] for row in block} - {DEEP_NAME},
                         {self.code_rows()[card_code(self)]["Full Account Name"]})

    def test_the_mapping_and_limitations_reports_name_the_parents_and_the_collisions(self):
        mapping = self.rows(self.package_members[adapters.GNUCASH_ACCOUNT_MAP_MEMBER])
        by_code = {row["canonical_code"]: row for row in mapping}
        deep = by_code[NESTED_LEAF]
        self.assertEqual(deep["canonical_parent_code"], NESTED_MIDDLE)
        self.assertEqual(deep["target_account_name"], DEEP_NAME)
        self.assertIn(f"canonical parents emitted as their own accounts with their own "
                      f"codes: {NESTED_MIDDLE}, {NESTED_PARENT}", deep["target_notes"])
        self.assertIn("Only the category root is created by the adapter.",
                      deep["target_notes"])
        qbo_mapping = {row["canonical_code"]: row for row in
                       self.rows(self.package_members[adapters.QBO_ACCOUNT_MAP_MEMBER])}
        self.assertEqual(qbo_mapping[NESTED_LEAF]["canonical_parent_code"], NESTED_MIDDLE)
        self.assertEqual(qbo_mapping[NESTED_LEAF]["target_emitted"], "true")
        self.assertIn("canonical parent is 9011", qbo_mapping[NESTED_LEAF]["target_notes"])
        limitations = self.rows(self.package_members[adapters.MEMBER_LIMITATIONS])
        renamed = next(row for row in limitations
                       if row["status"] == "renamed in the target")
        for code in (TWIN_LABEL[1], RENAMED_PARENT):
            self.assertIn(code, renamed["field_or_fact"],
                          f"{code} was renamed in the target without being declared")

    def test_the_nested_chart_does_not_disturb_the_money(self):
        totals = self.package["manifest"]["totals"]
        self.assertEqual(totals["rendered_debit_cents"], totals["declared_debit_cents"])
        self.assertEqual(totals["rendered_credit_cents"], totals["declared_credit_cents"])
        self.assertEqual(totals["trial_balance_net_debit_cents"],
                         totals["trial_balance_net_credit_cents"])
        nets: dict = {}
        for row in self.rows(self.package_members[adapters.GNUCASH_TRANSACTIONS_MEMBER]):
            code = next(item["Account Code"] for item in self.account_rows()
                        if item["Full Account Name"] == row["Full Account Name"])
            nets[code] = nets.get(code, 0) + cents_of(row["Amount Num"])
        self.assertEqual(nets[NESTED_LEAF], DEEP_CHARGE_CENTS)
        for row in self.rows(self.archive_members["trial_balance.csv"]):
            self.assertEqual(nets.get(row["code"], 0),
                             int(row["ending_debit_cents"]) - int(row["ending_credit_cents"]),
                             f"account {row['code']} would import at a different balance "
                             "than the archive reports")


# ---------------------------------------------------------------------------
# The account-type rule through the real archive: books whose chart nests across families.
#
# The accepted starter chart is flat, so neither direction of the rule had ever been exercised
# end to end. These books add chart-only accounts (never posted to) so the postings, reports
# and register facts of the shared book are untouched and only the adapter's reading of
# chart_of_accounts.csv changes.
# ---------------------------------------------------------------------------

INCOMPATIBLE_PARENT_CODE = "9200"
INCOMPATIBLE_CHILD_CODE = "9210"
SUPPORTED_HOLDER_CODE = "9220"
SUPPORTED_ASSET_CHILD_CODE = "9221"
SUPPORTED_EXPENSE_CODE = "9230"
SUPPORTED_INCOME_CHILD_CODE = "9231"


class IncompatibleChartBook(MultiSplitAdapterBook):
    """The shared M7 book plus a nesting the GnuCash tree cannot hold: an expense-category
    account under an asset-category account.

    Both accounts are chart-only and not posting-eligible, so no journal line can reach them
    and the shared book's amounts are unchanged: what is under test is the adapter's reading
    of the canonical chart, not a posting path.
    """

    def setUp(self):
        super().setUp()
        holder = LedgerAccount.objects.create(
            code=INCOMPATIBLE_PARENT_CODE, label="Statement Holding View",
            category="asset", role="asset_receivable_view", currency="USD",
            posting_allowed=False)
        LedgerAccount.objects.create(
            code=INCOMPATIBLE_CHILD_CODE, label="Statement Expense View",
            category="expense", role="expense", currency="USD", parent=holder,
            posting_allowed=False)
        self.built = self.download()
        self.archive_members = self.members(self.built)


class IncompatibleChartAdapterTests(IncompatibleChartBook):
    def test_the_canonical_archive_still_carries_the_books_as_the_books_have_them(self):
        """The refusal belongs to the adapter. The archive is the book of record, it is still
        built, and it is still balanced with the nesting inside it."""
        chart = {row["code"]: row for row in
                 self.rows(self.archive_members["chart_of_accounts.csv"])}
        self.assertEqual(chart[INCOMPATIBLE_CHILD_CODE]["parent_code"], INCOMPATIBLE_PARENT_CODE)
        self.assertEqual(chart[INCOMPATIBLE_CHILD_CODE]["category"], "expense")
        self.assertEqual(chart[INCOMPATIBLE_PARENT_CODE]["category"], "asset")
        totals = {row["band"]: row for row in
                  self.rows(self.archive_members["trial_balance_totals.csv"])}
        self.assertEqual(totals["ending"]["debit_cents"], totals["ending"]["credit_cents"])

    def test_the_adapter_build_refuses_the_nesting_and_writes_no_package(self):
        with self.assertRaises(adapters.AdapterHierarchyError) as caught:
            adapters.build_target_adapters(self.built)
        message = str(caught.exception)
        self.assertIsInstance(caught.exception, adapters.AdapterLayoutError,
                              "the owner path catches AdapterLayoutError, so the refusal it "
                              "shows is this one")
        self.assertIn(INCOMPATIBLE_CHILD_CODE, message)
        self.assertIn(INCOMPATIBLE_PARENT_CODE, message)
        self.assertIn("category expense", message)
        self.assertIn("category asset", message)
        self.assertIn(adapters.HIERARCHY_REVIEW_DATE, message)
        self.assertIn("Nothing was written", message)
        self.assertIn("canonical archive itself is not refused", message)
        # The refusal is not a strategy preference journal-only would override.
        with self.assertRaises(adapters.AdapterHierarchyError):
            adapters.build_target_adapters(
                self.built, migration_strategy=adapters.STRATEGY_JOURNAL_ONLY)

    def test_the_preview_plan_refuses_the_chart_the_build_refuses(self):
        with self.assertRaises(adapters.AdapterHierarchyError):
            adapters.build_adapter_plan(self.built)

    def test_the_refusal_is_the_pair_not_the_book(self):
        """Remove the two chart-only accounts and the same book, with the same postings,
        builds adapters again: the refusal names a nesting the target cannot hold, not a
        blanket ban on nested accounts."""
        LedgerAccount.objects.get(code=INCOMPATIBLE_CHILD_CODE).delete()
        LedgerAccount.objects.get(code=INCOMPATIBLE_PARENT_CODE).delete()
        package = adapters.build_target_adapters(self.download())
        self.assertTrue(package["bytes"])
        self.assertEqual(package["manifest"]["targets"]["gnucash"]["account_type_rule"]
                         ["reviewed_on"], adapters.HIERARCHY_REVIEW_DATE)
        self.assertIs(package["manifest"]["claims"]["gnucash_account_import_executed_by_this_app"],
                      False)


class IncompatibleChartPageTests(IncompatibleChartBook, AdapterPageFormMixin):
    """The owner path presents the refusal the module raises: an error message, the page back
    with its own preview, and no bytes."""

    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(username="synthetic-owner",
                                             password="synthetic-password")
        self.client.force_login(self.owner)

    def test_the_page_build_refuses_the_chart_and_downloads_nothing(self):
        preview = self.client.get("/export/adapters/?" + APRIL_MAY_QUERY)
        response = self.client.post("/export/adapters/build/", self.build_fields(preview))
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.get("Content-Type"), "application/zip")
        messages = self.messages_of(response)
        self.assertIn(INCOMPATIBLE_CHILD_CODE, messages)
        self.assertIn(INCOMPATIBLE_PARENT_CODE, messages)
        self.assertIn("Nothing was written", messages)
        self.assertIn("canonical archive itself is not refused", messages)
        # The page re-renders with a fresh preview and a fresh token: the refusal does not
        # leave an approval lying around that a later build could spend.
        self.assertIn("Selection digest: <code>", response.content.decode())

    def test_the_page_states_the_rule_and_the_accepted_pairs_before_approval(self):
        body = self.client.get("/export/adapters/?" + APRIL_MAY_QUERY).content.decode()
        self.assertIn("GnuCash account types in the tree", body)
        self.assertIn(adapters.HIERARCHY_REVIEW_DATE, body)
        self.assertIn("Accepted mixed-type nestings", body)

    def test_the_canonical_archive_download_still_works_for_the_same_books(self):
        """An adapter refusal never blocks the export page: the archive stays downloadable
        through its own preview and approval."""
        preview = self.client.get("/export/archive/?" + APRIL_MAY_QUERY)
        response = self.client.post("/export/archive/download/", {
            "package": "business", "start": APRIL_START.isoformat(),
            "end": MAY_END.isoformat(), "token": self.token_from(preview),
            "acknowledge_omissions": "1"})
        self.assertEqual(response.get("Content-Type"), "application/zip")
        b"".join(response.streaming_content)


class MixedFamilyChartAdapterTests(MultiSplitAdapterBook):
    """The shared M7 book plus the mixed-type nestings GnuCash's rule accepts: an
    Asset-category account under a Liability-category account, and an Income-category account
    under an Expense-category account.

    These must build. A blanket "a child must match its parent" rule would refuse them, and
    refusing a combination the target supports is the failure this review asked to rule out.
    """

    def setUp(self):
        super().setUp()
        holder = LedgerAccount.objects.create(
            code=SUPPORTED_HOLDER_CODE, label="Card Rebate Holding", category="liability",
            role="liability_card", currency="USD", posting_allowed=False)
        LedgerAccount.objects.create(
            code=SUPPORTED_ASSET_CHILD_CODE, label="Rebate Receivable View", category="asset",
            role="asset_receivable_view", currency="USD", parent=holder, posting_allowed=False)
        expense = LedgerAccount.objects.create(
            code=SUPPORTED_EXPENSE_CODE, label="Office Costs", category="expense",
            role="expense", currency="USD", posting_allowed=False)
        LedgerAccount.objects.create(
            code=SUPPORTED_INCOME_CHILD_CODE, label="Rebates Received", category="income",
            role="income_service", currency="USD", parent=expense, posting_allowed=True)
        self.built = self.download()
        self.archive_members = self.members(self.built)
        self.package = adapters.build_target_adapters(self.built)
        self.package_members = self.members(self.package)

    def account_rows(self) -> list:
        return self.rows(self.package_members[adapters.GNUCASH_ACCOUNTS_MEMBER])

    def code_rows(self) -> dict:
        return {row["Account Code"]: row for row in self.account_rows() if row["Account Code"]}

    def test_the_accepted_nestings_build_and_keep_each_account_s_own_type(self):
        codes = self.code_rows()
        self.assertEqual(codes[SUPPORTED_HOLDER_CODE]["Type"], "Liability")
        self.assertEqual(codes[SUPPORTED_ASSET_CHILD_CODE]["Type"], "Asset",
                         "an Asset child under a Liability parent is legal in the target: the "
                         "adapter emits it instead of re-typing it to match the parent")
        self.assertEqual(codes[SUPPORTED_ASSET_CHILD_CODE]["Full Account Name"],
                         "Liabilities:Card Rebate Holding:Rebate Receivable View")
        self.assertEqual(codes[SUPPORTED_EXPENSE_CODE]["Type"], "Expense")
        self.assertEqual(codes[SUPPORTED_INCOME_CHILD_CODE]["Type"], "Income")
        self.assertEqual(codes[SUPPORTED_INCOME_CHILD_CODE]["Full Account Name"],
                         "Expenses:Office Costs:Rebates Received")
        names = [row["Full Account Name"] for row in self.account_rows()]
        self.assertEqual(len(names), len(set(names)))
        grouping = [row for row in self.account_rows() if not row["Account Code"]]
        self.assertEqual({row["Full Account Name"] for row in grouping},
                         {"Assets", "Liabilities", "Equity", "Income", "Expenses"},
                         "the grouping roots follow the top-level accounts under them")
        order = {row["Account Code"]: index for index, row in enumerate(self.account_rows())
                 if row["Account Code"]}
        self.assertLess(order[SUPPORTED_HOLDER_CODE], order[SUPPORTED_ASSET_CHILD_CODE])
        self.assertLess(order[SUPPORTED_EXPENSE_CODE], order[SUPPORTED_INCOME_CHILD_CODE])

    def test_the_flattened_quickbooks_chart_and_the_mapping_report_still_name_them(self):
        qbo = {row["Number"]: row for row in
               self.rows(self.package_members[adapters.QBO_ACCOUNTS_MEMBER])}
        self.assertNotIn(SUPPORTED_ASSET_CHILD_CODE, qbo,
                         "a non-posting chart account is not emitted into QuickBooks")
        self.assertIn(SUPPORTED_INCOME_CHILD_CODE, qbo)
        self.assertEqual(qbo[SUPPORTED_INCOME_CHILD_CODE]["Type"], adapters.QBO_TYPE_INCOME)
        mapping = {row["canonical_code"]: row for row in
                   self.rows(self.package_members[adapters.QBO_ACCOUNT_MAP_MEMBER])}
        self.assertEqual(mapping[SUPPORTED_ASSET_CHILD_CODE]["canonical_parent_code"],
                         SUPPORTED_HOLDER_CODE)
        self.assertIn(f"canonical parent is {SUPPORTED_HOLDER_CODE}",
                      mapping[SUPPORTED_ASSET_CHILD_CODE]["target_notes"])
        limitations = self.rows(self.package_members[adapters.MEMBER_LIMITATIONS])
        subaccounts = next(row for row in limitations
                           if row["field_or_fact"] == "chart subaccount type compatibility")
        self.assertEqual(subaccounts["status"], "not applicable and not verified",
                         "the adapter flattens the QuickBooks chart, so it must not claim a "
                         "QuickBooks subaccount type rule it never read")

    def test_the_accepted_nestings_do_not_move_any_amount(self):
        totals = self.package["manifest"]["totals"]
        self.assertEqual(totals["rendered_debit_cents"], totals["declared_debit_cents"])
        self.assertEqual(totals["rendered_credit_cents"], totals["declared_credit_cents"])
        self.assertEqual(totals["trial_balance_net_debit_cents"],
                         totals["trial_balance_net_credit_cents"])
        trial = {row["code"]: row for row in self.rows(self.archive_members["trial_balance.csv"])}
        for code in (SUPPORTED_HOLDER_CODE, SUPPORTED_ASSET_CHILD_CODE, SUPPORTED_EXPENSE_CODE,
                     SUPPORTED_INCOME_CHILD_CODE):
            row = trial.get(code)
            if row is None:
                continue  # an account with no posted line carries no trial-balance row
            self.assertEqual(int(row["ending_debit_cents"]), int(row["ending_credit_cents"]),
                             f"chart-only account {code} reached the trial balance with a "
                             "balance it never earned")
        declared = {row["band"]: row for row in
                    self.rows(self.archive_members["trial_balance_totals.csv"])}
        self.assertEqual(totals["trial_balance_ending_debit_cents"],
                         int(declared["ending"]["debit_cents"]))
        self.assertEqual(totals["trial_balance_ending_credit_cents"],
                         int(declared["ending"]["credit_cents"]))
