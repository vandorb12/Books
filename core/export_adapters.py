"""M7-005 target adapters: GnuCash and QuickBooks Online layouts from the archive.

Controlling contracts: ``M7_005_TICKET.md`` (build account and journal layouts from
the canonical archive; match a clean GnuCash trial balance; verify a multi-split entry
and a reversal; compare the QBO layouts and totals against canonical records; keep a
live QBO import unverified unless actually tested; demonstrate invoice/customer
feasibility separately; prevent duplicate receipt revenue; no QuickBooks Desktop IIF
and no full-migration claim), ``V1_PORTABILITY.md`` §V1 deliverable (generate a GnuCash
import set and a QuickBooks Online CSV mapping *from the same source records*; "target
files are adapters, not the archive's source of truth"; include a mapping/limitations
report for fields the target cannot import; "never claim a complete target migration
merely because a CSV uploads") and its guardrail ("if target import semantics would
double-count cash-basis activity, especially importing operational invoices alongside
receipt postings, the adapter must warn and require an explicit migration strategy"),
and ``M7_ROADMAP.md`` §Resolve before the affected slice starts (the M7-005 decision:
the chart and multi-split journal adapter are the required clean-book test; the
invoice/customer adapter is a separate feasibility check).

What this module owns
---------------------
One read of an already-approved M7-004 archive, and the target layouts derived from it.

* **The archive is the only input.** ``build_target_adapters`` takes the exact dict
  ``core.export_archive.build_export_archive`` returned — the ZIP the owner approved
  against a previewed selection digest — re-reads its members, checks every member
  against the manifest's recorded SHA-256, and refuses an archive whose bytes no longer
  match its own manifest. The adapters read ``chart_of_accounts.csv``,
  ``journal_entries.csv``, ``journal_lines.csv``, ``trial_balance.csv``,
  ``invoices.csv``, ``invoice_line_items.csv`` and ``clients.csv``. They re-derive no
  amount from a report and they never read the database: ``V1_PORTABILITY.md`` "target
  files are adapters, not the archive's source of truth", and the archive is the copy of
  the ledger the owner already approved.
* **Money stays integer.** Every target amount is rendered from the archive's exact
  ``*_cents`` column through ``Decimal`` with a fixed two-place exponent: no float is
  ever built, no amount is rounded, and every target transaction's split amounts sum to
  exactly zero cents (the same balanced-entry invariant ``M0_POSTING_RULES.md`` enforces
  before posting, checked again on the rendered file).
* **Stable IDs survive.** The canonical journal entry id names each target transaction
  (GnuCash ``Transaction ID``/``Number``; QBO ``Journal No.``), the canonical ledger code
  names each target account (GnuCash ``Account Code``; QBO ``Number``), and the canonical
  journal line id travels in the per-split memo/description. Reversal and replacement
  links travel as text in the transaction-level notes, because neither target has a
  linked-reversal concept the documented import layouts can carry.
* **Duplicate revenue is refused, not warned away.** The archive carries both the posted
  cash-basis receipt entries and the operational invoices for the same money. The only
  whole-book strategy this adapter offers is ``journal-only``: the target book is the
  posted ledger. An invoice-import mode is *not* offered, and neither ``invoices-only``
  nor ``journal-and-invoices`` is accepted, because no tested v1 migration strategy
  accounts for the whole invoice lifecycle — partial payments, client credits, funded
  corrections and retractions, vendor refunds, and legacy externally settled invoices
  whose payment history the books do not hold. Dropping the receipt postings that an
  invoice import would duplicate is not a proven safety proof: it removes cash movement
  and credit history whose lifecycle this app has not tested against a target book. So
  combining the two sides is a refusal, and the invoice/customer layouts are documented
  as a feasibility note the owner can read, with the warning attached, instead of being
  emitted as import files.
* **Nothing is invented.** Where a target column needs a value this book does not record
  (a QuickBooks detail type, a GnuCash price for a mileage line), the adapter leaves the
  cell empty and declares it in the mapping/limitations report as needing the owner's
  decision, rather than guessing a vendor-specific value.
* **The account tree is checked against the target's own type rule.** GnuCash's engine
  defines which account types may parent which (``xaccParentAccountTypesCompatibleWith``
  and ``xaccAccountTypesCompatible``, ``Account.cpp``), and the manual states the same rule
  as the account types a parent account's editor will offer. That rule is *not* "a child
  must match its parent": an Asset or Liability child may sit under an Asset or Liability
  parent, an Income or Expense child under an Income or Expense parent, and an Equity child
  only under an Equity parent. This adapter emits the legal mixed-type nestings with each
  account keeping its own canonical type, and refuses the pairs the rule rejects, because
  the account file would otherwise ask GnuCash for a tree its own engine declares invalid.
  The rule was read from the engine documentation, not from a run: the account CSV import
  itself is marked unverified in the manifest, the limitations file and the claims, and no
  combination is refused on a guess.

Boundary: no QuickBooks Desktop IIF and no whole-book migration claim (V1_PORTABILITY);
no live QuickBooks call and no claim that a QuickBooks import succeeded; no GnuCash
execution inside this app (the clean-book import is run outside the app against the
recorded GnuCash version, and the manifest says plainly whether it was run); no personal
register adapters (V1_PORTABILITY rule 6); no posting, reclassification or reconciliation
change anywhere.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from decimal import Decimal

from . import export_archive as canonical

ADAPTER_VERSION = "m7-005-adapters-1"

#: Every target layout in this module was read from the sources below on this date.
#: The URLs and this date travel in the adapter manifest, so a recipient can re-check
#: the layout against the vendor's own current documentation.
SOURCE_REVIEW_DATE = "2026-12-05"

#: The two account-hierarchy sources were read later, on this date. They are dated apart
#: from the layout review above because those layouts were not re-read on this date, and a
#: recipient has to be able to tell which claim was checked when.
HIERARCHY_REVIEW_DATE = "2026-12-10"

#: The dates a ``SOURCES`` row may carry. A source dated outside this set is a mistake,
#: not a detail.
REVIEW_DATES = (SOURCE_REVIEW_DATE, HIERARCHY_REVIEW_DATE)

SOURCES = [
    {"id": "gnucash-csv-wiki", "reviewed_on": SOURCE_REVIEW_DATE,
     "url": "https://code.gnucash.org/wiki/CSV_Import/Export",
     "verifies": ("CSV transaction import fields, the multi-split mode and its "
                  "Transaction ID grouping field")},
    {"id": "gnucash-manual-trans-import", "reviewed_on": SOURCE_REVIEW_DATE,
     "url": "https://www.gnucash.org/docs/v5/C/gnucash-manual/trans-import.html",
     "verifies": ("the required CSV columns (Date, Account, Description, "
                  "Deposit/Withdrawal), the mappable field list, the multi-split "
                  "consecutive-line rule and its worked example")},
    {"id": "gnucash-manual-trans-export", "reviewed_on": SOURCE_REVIEW_DATE,
     "url": "https://www.gnucash.org/docs/v5/C/gnucash-manual/trans-export.html",
     "verifies": ("the multiline transaction export header and which fields are "
                  "transaction-level (first line only) versus per-split")},
    {"id": "gnucash-account-csv-header", "reviewed_on": SOURCE_REVIEW_DATE,
     "url": "https://code.gnucash.org/wiki/Using_GnuCash",
     "verifies": ("the account CSV header: Type, Full Account Name, Account Name, "
                  "Account Code, Description, Account Colour, Notes, Symbol, "
                  "Namespace, Hidden, Tax Info, Placeholder")},
    {"id": "gnucash-manual-invoice-import", "reviewed_on": SOURCE_REVIEW_DATE,
     "url": "https://www.gnucash.org/docs/v5/C/gnucash-guide/busnss-imp-bills-invoices.html",
     "verifies": ("the 22-field invoice import sequence, the mandatory fields, the "
                  "posted-invoice Accounts Receivable requirement, and that credit "
                  "notes are not supported")},
    {"id": "gnucash-manual-customer-import", "reviewed_on": SOURCE_REVIEW_DATE,
     "url": "https://www.gnucash.org/docs/v5/C/gnucash-guide/busnss-imp-customer-vendor.html",
     "verifies": ("the 19-field customer import sequence and the rule that a row "
                  "with no billing address line is ignored")},
    {"id": "gnucash-engine-account-compatibility", "reviewed_on": HIERARCHY_REVIEW_DATE,
     "url": "https://cvs.gnucash.org/docs/STABLE/group__Engine.html",
     "verifies": ("the current engine's parent/child account-type rule: "
                  "xaccAccountTypesCompatible(parent_type, child_type) returns TRUE only "
                  "when the parent is in xaccParentAccountTypesCompatibleWith(child_type) "
                  "— Account.cpp:4435 and Account.cpp:4388. For an Asset or Liability "
                  "child the legal parents are Bank, Cash, Asset, Stock, Mutual Fund, "
                  "Currency, Credit Card, Liability, A/P and A/R; for an Income or "
                  "Expense child they are Income and Expense; for an Equity child only "
                  "Equity; each also accepts the hidden Root account")},
    {"id": "gnucash-manual-acct-types", "reviewed_on": HIERARCHY_REVIEW_DATE,
     "url": "https://code.gnucash.org/website/docs/v2.4/C/gnucash-help/acct-types.html",
     "verifies": ("the same rule as the account types the account editor offers for a "
                  "new child: an Asset, Bank, Cash, Credit Card, Liability, A/P or A/R "
                  "parent takes 'all accounts except Equity, Expense and Income'; an "
                  "Expense or Income parent takes 'only Expense or Income'; an Equity "
                  "parent takes 'only Equity'")},
    {"id": "qbo-journal-import", "reviewed_on": SOURCE_REVIEW_DATE,
     "url": ("https://quickbooks.intuit.com/learn-support/en-us/help-article/"
             "import-export-data-files/import-journal-entries-quickbooks-online/"
             "L4tQBwbs7_US_en_US"),
     "article_updated": "2026-08-04",
     "verifies": ("Journal No., Journal Date, Account Name, Journal/Description, "
                  "Debits, Credits; accounts must already exist in the chart; account "
                  "numbers must be turned off; journal lines must name a parent "
                  "account, or 'Parent account: Sub Account'")},
    {"id": "qbo-chart-import", "reviewed_on": SOURCE_REVIEW_DATE,
     "url": ("https://quickbooks.intuit.com/learn-support/en-global/help-article/"
             "import-export-files/import-chart-accounts-quickbooks-online/"
             "L9Res1eb1_ROW_en"),
     "verifies": ("Account Name, Type, Detail Type, optional Number and Currency; "
                  "subaccounts are written in the Account Name column; the sample "
                  "rows show the Type values 'Cash and cash equivalents', 'Income' "
                  "and 'Cost of Sales' with the Detail Types 'Savings', 'Money "
                  "Market', 'Sales of Product Income', 'Supplies & Materials'; the "
                  "import step tells the owner to choose account types and detail "
                  "types themselves")},
]

#: The only whole-book strategy this adapter offers, and the default.
STRATEGY_JOURNAL_ONLY = "journal-only"
AVAILABLE_MIGRATION_STRATEGIES = (STRATEGY_JOURNAL_ONLY,)
DEFAULT_MIGRATION_STRATEGY = STRATEGY_JOURNAL_ONLY

#: The strategies an owner might ask for that this adapter refuses, each with the
#: reason it is refused. They are named constants so the refusal is a decision recorded
#: in the code and in the manifest, not a generic error message.
STRATEGY_INVOICES_ONLY = "invoices-only"
STRATEGY_BOTH = "journal-and-invoices"
REFUSED_MIGRATION_STRATEGIES = {
    STRATEGY_INVOICES_ONLY: (
        "importing operational invoices instead of the posted ledger is not offered: "
        "the invoice lifecycle this book records (partial payments, client credits, "
        "funded corrections and retractions, vendor refunds, legacy externally settled "
        "invoices with unknown payment history) has no tested migration strategy that "
        "keeps the target book economically complete without the cash-basis receipt "
        "postings. Omitting those postings is not a proven way to avoid double revenue: "
        "it removes cash movement and credit history the target then cannot show."),
    STRATEGY_BOTH: (
        "importing operational invoices alongside the cash-basis receipt postings is "
        "refused outright (V1_PORTABILITY.md guardrail): the same client money would "
        "exist twice in the target book, once as an invoice/receivable and once as a "
        "receipt posting. No tested v1 migration strategy prevents that doubling, so "
        "the adapter does not emit an apparently balanced but economically duplicate "
        "book."),
}

#: ``JournalEntry.source_refs`` kinds that mark a posted entry as the cash-basis receipt
#: of money a client owes on an operational invoice. The adapter never withholds them:
#: it counts and totals them so the manifest can state exactly what an invoice import
#: would duplicate, which is the warning V1_PORTABILITY.md asks for.
RECEIPT_POSTING_SOURCE_KINDS = frozenset({"m3_receipt", "m3_application"})

MEMBER_MANIFEST = "adapter-manifest.json"
MEMBER_README = "ADAPTERS.md"
MEMBER_LIMITATIONS = "adapter_limitations.csv"
#: The disclosure file behind the duplicate-revenue warning: every cash-basis receipt
#: posting the journal adapter carries, so an owner who is tempted to import invoices
#: into the same target book can see exactly which postings would be duplicated.
MEMBER_RECEIPT_EXPOSURE = "duplicate_revenue_exposure.csv"

GNUCASH_ACCOUNTS_MEMBER = "gnucash/accounts.csv"
GNUCASH_TRANSACTIONS_MEMBER = "gnucash/transactions.csv"
GNUCASH_ACCOUNT_MAP_MEMBER = "gnucash/account_mapping.csv"
QBO_ACCOUNTS_MEMBER = "qbo/accounts.csv"
QBO_JOURNALS_MEMBER = "qbo/journal_entries.csv"
QBO_ACCOUNT_MAP_MEMBER = "qbo/account_mapping.csv"

#: The archive members every adapter build reads. An archive missing one of these is
#: not the canonical business archive this adapter is defined against.
REQUIRED_ARCHIVE_MEMBERS = (
    "chart_of_accounts.csv", "journal_entries.csv", "journal_lines.csv",
    "trial_balance.csv", "trial_balance_totals.csv", "invoices.csv",
    "invoice_line_items.csv", "clients.csv")

# --- GnuCash layouts -------------------------------------------------------------

#: A subset of the documented account CSV header, with the documented names.
#: Account Colour, Symbol, Namespace, Hidden and Tax Info are omitted because this
#: book records no such fact; each omission is declared in the limitations file.
GNUCASH_ACCOUNT_COLUMNS = ("Type", "Full Account Name", "Account Name", "Account Code",
                           "Description", "Notes", "Placeholder")

#: GnuCash's five account types, used as the account CSV ``Type`` values.
GNUCASH_ACCOUNT_TYPES = {
    "asset": "Asset", "liability": "Liability", "equity": "Equity",
    "income": "Income", "expense": "Expense",
}

#: The grouping accounts the adapter creates so every leaf sits under a category root,
#: the shape GnuCash's own account tree and multi-split example use
#: (``Assets:Checking``, ``Expenses:Taxes:Federal``).
GNUCASH_CATEGORY_ROOTS = {
    "asset": ("Assets", "Asset"), "liability": ("Liabilities", "Liability"),
    "equity": ("Equity", "Equity"), "income": ("Income", "Income"),
    "expense": ("Expenses", "Expense"),
}

#: GnuCash's parent/child account-type rule, transcribed for the five types this adapter
#: emits. Keyed by the child's category: the value is the set of parent categories GnuCash
#: accepts for a child of that category (the hidden Root account is always a legal parent,
#: and it is what the adapter's category grouping account stands in for).
#:
#: Read from the target, not inferred from the archive:
#: ``xaccParentAccountTypesCompatibleWith(child_type)`` (``Account.cpp:4388``) returns the
#: parent types a child may have — Bank, Cash, Asset, Stock, Mutual Fund, Currency, Credit
#: Card, Liability, A/P and A/R for an Asset or Liability child; Income and Expense for an
#: Income or Expense child; Equity only for an Equity child — and
#: ``xaccAccountTypesCompatible(parent_type, child_type)`` (``Account.cpp:4435``) is TRUE
#: exactly when the parent is in that set. The manual states the same rule from the other
#: side: an Asset/Bank/Cash/Credit Card/Liability/A-P/A-R parent offers "all accounts except
#: Equity, Expense and Income", an Expense or Income parent offers "only Expense or Income",
#: an Equity parent offers "only Equity".
#:
#: So this is *not* a rule that a child must match its parent. Asset under Liability,
#: Liability under Asset, Income under Expense and Expense under Income are legal in the
#: target, and ``_gnucash_account_rows`` emits them with each account keeping its own
#: canonical type. Only a pair outside this table is refused.
GNUCASH_ALLOWED_PARENT_CATEGORIES = {
    "asset": frozenset({"asset", "liability"}),
    "liability": frozenset({"asset", "liability"}),
    "income": frozenset({"income", "expense"}),
    "expense": frozenset({"income", "expense"}),
    "equity": frozenset({"equity"}),
}

#: The mixed-type nestings a reviewer might expect this adapter to refuse and it does not,
#: stated as ``(parent category, child category)`` so a recipient can see the acceptance is
#: a decision read from the target's rule, not an accident.
GNUCASH_ACCEPTED_MIXED_TYPES = (
    ("asset", "liability"), ("liability", "asset"),
    ("income", "expense"), ("expense", "income"),
)


def account_type_rule() -> dict:
    """The account-tree rule this adapter enforces, as the manifest and the preview page
    state it: the table, the accepted mixed-type pairs, the date it was read, and the fact
    that the account import itself was never run here."""
    return {
        "allowed_parent_categories": {
            child: sorted(parents) for child, parents
            in sorted(GNUCASH_ALLOWED_PARENT_CATEGORIES.items())},
        "accepted_mixed_type_pairs": [f"{parent} parent -> {child} child"
                                      for parent, child in GNUCASH_ACCEPTED_MIXED_TYPES],
        "verified_from": ["gnucash-engine-account-compatibility", "gnucash-manual-acct-types"],
        "reviewed_on": HIERARCHY_REVIEW_DATE,
        "reason": ("GnuCash's engine names which account types may parent which. A pair "
                   "outside that table cannot be written as an account tree the target "
                   "accepts, so the adapters refuse the build instead of emitting a chart "
                   "GnuCash would reject or silently re-type. A child is not required to "
                   "match its parent: the accepted pairs above are emitted with each "
                   "account keeping its own canonical type."),
        "account_csv_import_executed_by_this_app": False,
        "account_csv_import_verified_by_this_app": False,
    }

#: A subset of the documented multiline transaction export header, in the documented
#: order. ``Void Reason``, ``Action``, ``Amount with Sym``, ``Reconcile Date`` and
#: ``Rate/Price`` are deliberately absent: this book has no void, no check action, no
#: per-line reconciliation state and no currency conversion to carry, and the
#: limitations file says so instead of shipping empty columns silently.
GNUCASH_TRANSACTION_COLUMNS = (
    "Date", "Transaction ID", "Number", "Description", "Notes", "Commodity/Currency",
    "Memo", "Full Account Name", "Account Name", "Amount Num", "Reconcile")

#: The mapping the owner must choose in GnuCash's CSV importer for these columns.
#: Recorded here so the import instructions and the file cannot drift apart.
GNUCASH_IMPORT_FIELD_MAP = [
    {"column": "Date", "gnucash_field": "Date"},
    {"column": "Transaction ID", "gnucash_field": "Transaction ID (multi-split)"},
    {"column": "Number", "gnucash_field": "Num"},
    {"column": "Description", "gnucash_field": "Description"},
    {"column": "Notes", "gnucash_field": "Notes"},
    {"column": "Commodity/Currency", "gnucash_field": "Transaction Commodity"},
    {"column": "Memo", "gnucash_field": "Memo"},
    {"column": "Full Account Name", "gnucash_field": "Account"},
    {"column": "Account Name", "gnucash_field": "None (informational leaf name)"},
    {"column": "Amount Num", "gnucash_field": "Deposit"},
    {"column": "Reconcile", "gnucash_field": "None (left unreconciled)"},
]

#: The invoice import field sequence, in the documented order (22 fields, 21 separators).
#: Recorded as the verified layout behind the feasibility note: this adapter documents
#: the layout and refuses to emit invoice rows, because no tested migration strategy
#: makes an invoice import safe next to the cash-basis receipt postings.
GNUCASH_INVOICE_FIELDS = (
    "id", "date_opened", "owner_id", "billingid", "notes", "date", "desc", "action",
    "account", "quantity", "price", "disc_type", "disc_how", "discount", "taxable",
    "taxincluded", "tax_table", "date_posted", "due_date", "account_posted",
    "memo_posted", "accu_splits")

#: The customer import field sequence, in the documented order (19 fields, 18
#: separators). The manual's own summary line spells ``shiphone``; the field list and
#: the example both use ``shipphone``, which is what this adapter follows. Documented,
#: not emitted: a customer list exists only to serve an invoice import this adapter
#: refuses to offer.
GNUCASH_CUSTOMER_FIELDS = (
    "id", "company", "name", "addr1", "addr2", "addr3", "addr4", "phone", "fax",
    "email", "notes", "shipname", "shipaddr1", "shipaddr2", "shipaddr3", "shipaddr4",
    "shipphone", "shipfax", "shipmail")

# --- QuickBooks Online layouts ---------------------------------------------------

#: The six columns Intuit's journal-entry import article names, verbatim.
QBO_JOURNAL_COLUMNS = ("Journal No.", "Journal Date", "Account Name",
                       "Journal/Description", "Debits", "Credits")

#: The chart-of-accounts columns Intuit's chart import article names, verbatim.
QBO_ACCOUNT_COLUMNS = ("Account Name", "Type", "Detail Type", "Number", "Currency")

#: The only QuickBooks Type values this adapter emits, because these are the only ones
#: the cited Intuit article shows as sample rows. Every other account is left blank and
#: declared as needing the owner's mapping choice in the import's Type/Detail Type step,
#: which is what Intuit's own instructions tell the owner to do.
QBO_TYPE_CASH_AND_CASH_EQUIVALENTS = "Cash and cash equivalents"
QBO_TYPE_INCOME = "Income"
QBO_DETAIL_SAVINGS = "Savings"

NEEDS_HUMAN_MAPPING = ("needs human mapping: the cited Intuit article does not show a "
                       "value for this account, and Intuit's own import step tells the "
                       "owner to choose account types and detail types")

# --- errors ---------------------------------------------------------------------


class TargetAdapterError(Exception):
    """Base for every adapter refusal."""


class AdapterInputError(TargetAdapterError):
    """The input is not an approved canonical business archive, or an archive member
    the adapter needs is missing or no longer matches its own manifest hash."""


class AdapterMigrationError(TargetAdapterError):
    """The requested strategy would double-count cash-basis activity, or the archive
    has no invoice to import under an invoices-only strategy."""


class AdapterLayoutError(TargetAdapterError):
    """The canonical rows cannot be rendered into the target layout without inventing
    an account name, an amount or a value the books do not record."""


class AdapterHierarchyError(AdapterLayoutError):
    """The archive nests accounts in a type combination the target's own account tree does
    not accept.

    Raised from ``GNUCASH_ALLOWED_PARENT_CATEGORIES``, which is GnuCash's rule read from its
    engine, not a preference of this adapter. It is a subclass of ``AdapterLayoutError`` so
    every path that already refuses an unrenderable layout refuses this too, and the owner
    sees one kind of "the target cannot hold this" message. The fix belongs in the canonical
    chart — re-parent the account, or set its category through the reviewed chart path — not
    in the adapter, which will not silently re-type an account to make a tree fit."""


# --- public API -----------------------------------------------------------------


def build_adapter_plan(built_archive: dict, *, migration_strategy: str | None = None,
                       target_environment: dict | None = None) -> dict:
    """What the adapters would contain, before any file is written.

    The preview page renders this: the target columns, the account mapping with every
    value this book cannot supply, the limitations list, the migration-strategy decision
    with its refusal reasons, and the verification claims. It builds no bytes and touches
    no database.
    """
    assembled = _assemble(built_archive, migration_strategy, target_environment)
    manifest = _manifest(assembled)
    return {
        "version": ADAPTER_VERSION,
        "filename": _adapter_filename(assembled),
        "archive": assembled["archive"],
        "strategy": assembled["strategy"],
        "available_migration_strategies": list(AVAILABLE_MIGRATION_STRATEGIES),
        "refused_migration_strategies": dict(REFUSED_MIGRATION_STRATEGIES),
        "invoice_customer_feasibility": manifest["invoice_customer_feasibility"],
        "targets": manifest["targets"],
        "files": manifest["files"],
        "totals": assembled["totals"],
        "account_mapping": dict(assembled["account_mapping"]),
        "limitation_rows": assembled["limitation_rows"],
        "receipt_exposure": assembled["receipt_exposure"],
        "gnucash_blocks": assembled["gnucash_blocks"],
        "target_environment": assembled["target_environment"],
        "claims": dict(ADAPTER_CLAIMS),
    }


def build_target_adapters(built_archive: dict, *,
                          migration_strategy: str | None = None,
                          target_environment: dict | None = None) -> dict:
    """The adapter set: the target import files, the mapping/limitations report, and the
    manifest that binds them to the approved archive they were built from.

    ``built_archive`` must be the dict ``core.export_archive.build_export_archive``
    returned for an approved business-book export. The bytes are re-read and every member
    is checked against the manifest hash the archive itself recorded, so an adapter can
    never be built from an archive that was tampered with after the owner approved it.
    """
    assembled = _assemble(built_archive, migration_strategy, target_environment)
    members = assembled["members"]
    manifest = _manifest(assembled)
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True,
                                 ensure_ascii=False) + "\n").encode("utf-8")
    written = ([(MEMBER_MANIFEST, manifest_bytes), (MEMBER_README, _readme(assembled))]
               + [members[name] for name in assembled["member_order"]])
    return {
        "version": ADAPTER_VERSION,
        "filename": _adapter_filename(assembled),
        "content_type": "application/zip",
        "bytes": _zip_bytes(written, assembled["archive"]["generated_at"]),
        "manifest": manifest,
        "member_order": list(assembled["member_order"]),
    }


# --- the canonical read ----------------------------------------------------------


def _assemble(built_archive: dict, migration_strategy, target_environment) -> dict:
    strategy = _resolve_strategy(migration_strategy)
    members = _read_archive(built_archive)
    chart = _rows(members["chart_of_accounts.csv"])
    entries = _journal(members)
    trial = _rows(members["trial_balance.csv"])
    trial_totals = _rows(members["trial_balance_totals.csv"])
    invoices = _rows(members["invoices.csv"])
    line_items = _rows(members["invoice_line_items.csv"])
    clients = _rows(members["clients.csv"])

    paths = _account_paths(chart)
    gnucash_names = _unique_names(chart, paths, ":")
    qbo_names = _flat_names(chart)
    gnucash_accounts = _gnucash_account_rows(chart, paths, gnucash_names)
    qbo_accounts = _qbo_account_rows(chart, qbo_names)
    gnucash_transactions, gnucash_blocks = _gnucash_transaction_rows(
        entries, gnucash_names)
    qbo_journals = _qbo_journal_rows(entries, qbo_names,
                                     {row["Account Name"] for row in qbo_accounts})

    exposure = _receipt_exposure_rows(entries, chart)
    limitations = _limitation_rows(chart, entries, trial, invoices, line_items, clients,
                                   qbo_accounts, gnucash_names, qbo_names)
    account_mapping = {
        "gnucash": _mapping_rows("gnucash", chart, paths, gnucash_names, qbo_names),
        "quickbooks-online": _mapping_rows("quickbooks-online", chart, paths,
                                           gnucash_names, qbo_names),
    }
    member_order = (GNUCASH_ACCOUNTS_MEMBER, GNUCASH_TRANSACTIONS_MEMBER,
                    GNUCASH_ACCOUNT_MAP_MEMBER, QBO_ACCOUNTS_MEMBER,
                    QBO_JOURNALS_MEMBER, QBO_ACCOUNT_MAP_MEMBER,
                    MEMBER_RECEIPT_EXPOSURE, MEMBER_LIMITATIONS)
    return {
        "archive": _archive_echo(built_archive),
        "strategy": strategy,
        "target_environment": _environment_echo(target_environment),
        "chart": chart, "entries": entries, "trial": trial,
        "trial_totals": trial_totals,
        "invoices": invoices, "line_items": line_items, "clients": clients,
        "paths": paths, "gnucash_names": gnucash_names, "qbo_names": qbo_names,
        "limitation_rows": limitations,
        "receipt_exposure": exposure,
        "gnucash_blocks": gnucash_blocks,
        "account_mapping": account_mapping,
        "member_order": member_order,
        "members": {
            GNUCASH_ACCOUNTS_MEMBER: _csv(GNUCASH_ACCOUNTS_MEMBER,
                                          GNUCASH_ACCOUNT_COLUMNS, gnucash_accounts),
            GNUCASH_TRANSACTIONS_MEMBER: _csv(GNUCASH_TRANSACTIONS_MEMBER,
                                              GNUCASH_TRANSACTION_COLUMNS,
                                              gnucash_transactions),
            GNUCASH_ACCOUNT_MAP_MEMBER: _csv(
                GNUCASH_ACCOUNT_MAP_MEMBER, _MAP_COLUMNS, account_mapping["gnucash"]),
            QBO_ACCOUNTS_MEMBER: _csv(QBO_ACCOUNTS_MEMBER, QBO_ACCOUNT_COLUMNS,
                                      qbo_accounts),
            QBO_JOURNALS_MEMBER: _csv(QBO_JOURNALS_MEMBER, QBO_JOURNAL_COLUMNS,
                                      qbo_journals),
            QBO_ACCOUNT_MAP_MEMBER: _csv(
                QBO_ACCOUNT_MAP_MEMBER, _MAP_COLUMNS,
                account_mapping["quickbooks-online"]),
            MEMBER_RECEIPT_EXPOSURE: _csv(MEMBER_RECEIPT_EXPOSURE,
                                          _EXPOSURE_COLUMNS, exposure),
            MEMBER_LIMITATIONS: _csv(MEMBER_LIMITATIONS, _LIMITATION_COLUMNS, limitations),
        },
        "totals": _totals(entries, trial, trial_totals, exposure),
    }


def _resolve_strategy(migration_strategy) -> dict:
    """The strategy decision, including the refusal of the strategies that would
    double-count cash-basis activity (V1_PORTABILITY guardrail)."""
    if migration_strategy is None or migration_strategy == "":
        return {"chosen": DEFAULT_MIGRATION_STRATEGY, "requested": None,
                "default_applied": True, "refused": False,
                "reason": ("the default whole-book strategy: the target book is the "
                           "posted cash-basis ledger, so no operational invoice is "
                           "imported and no client money can be counted twice"),
                "available": list(AVAILABLE_MIGRATION_STRATEGIES)}
    if not isinstance(migration_strategy, str):
        raise AdapterInputError(
            f"migration strategy {migration_strategy!r} is not a named strategy: "
            f"this adapter offers {', '.join(AVAILABLE_MIGRATION_STRATEGIES)}.")
    if migration_strategy in REFUSED_MIGRATION_STRATEGIES:
        raise AdapterMigrationError(
            f"migration strategy {migration_strategy!r} is refused: "
            f"{REFUSED_MIGRATION_STRATEGIES[migration_strategy]} Nothing was written; "
            "choose journal-only and import the posted ledger, or keep the target book "
            "separate from the operational invoice records.")
    if migration_strategy not in AVAILABLE_MIGRATION_STRATEGIES:
        raise AdapterInputError(
            f"migration strategy {migration_strategy!r} is not a strategy this adapter "
            f"knows: it offers {', '.join(AVAILABLE_MIGRATION_STRATEGIES)}, and it "
            f"refuses {', '.join(sorted(REFUSED_MIGRATION_STRATEGIES))}.")
    return {"chosen": migration_strategy, "requested": migration_strategy,
            "default_applied": False, "refused": False,
            "reason": ("the whole target book is the posted cash-basis ledger: every "
                       "posted entry with its exact balanced splits, and no operational "
                       "invoice import"),
            "available": list(AVAILABLE_MIGRATION_STRATEGIES)}


def _read_archive(built_archive: dict) -> dict:
    """The approved archive's members, each checked against the hash its own manifest
    recorded. An archive that no longer matches its manifest is refused."""
    if (not isinstance(built_archive, dict) or "bytes" not in built_archive
            or "manifest" not in built_archive):
        raise AdapterInputError(
            "target adapters are built from the dict core.export_archive."
            "build_export_archive returned for an approved export: a hand-assembled "
            "dict or a loose CSV is not an archive this adapter will read.")
    manifest = built_archive["manifest"]
    if manifest.get("schema_version") != canonical.EXPORT_ARCHIVE_VERSION:
        raise AdapterInputError(
            f"this adapter reads a {canonical.EXPORT_ARCHIVE_VERSION} archive; the "
            f"archive supplied declares {manifest.get('schema_version')!r}.")
    if manifest.get("archive_kind") != "business-book":
        raise AdapterInputError(
            "target adapters are generated from the business book archive. The opt-in "
            "personal-register export has no target adapters: v1 personal finance "
            "stops at classification and balances (V1_PORTABILITY.md rule 6).")
    try:
        with zipfile.ZipFile(io.BytesIO(built_archive["bytes"])) as archive_file:
            members = {name: archive_file.read(name)
                       for name in archive_file.namelist()}
    except zipfile.BadZipFile as exc:
        raise AdapterInputError(f"the archive could not be opened: {exc}")
    recorded = {row["path"]: row.get("sha256") for row in manifest.get("files", [])
                if row.get("kind") == "csv"}
    for name in REQUIRED_ARCHIVE_MEMBERS:
        if name not in members:
            raise AdapterInputError(
                f"the archive does not contain {name}: adapters are built from the "
                "canonical archive rows, and this package is missing one of them.")
    for name, payload in members.items():
        if not name.endswith(".csv"):
            continue
        expected = recorded.get(name)
        if expected and hashlib.sha256(payload).hexdigest() != expected:
            raise AdapterInputError(
                f"{name} no longer hashes the way this archive's own manifest recorded: "
                "the adapters were not built. Download the archive the preview showed "
                "you and build the adapters from that package.")
    return members


def _rows(payload: bytes) -> list:
    return list(csv.DictReader(io.StringIO(payload.decode("utf-8"), newline="")))


def _cents(value) -> int:
    """One exact integer minor unit. A non-integer cell is a layout error, never a
    rounding opportunity."""
    if value in (None, ""):
        return 0
    text = str(value).strip()
    try:
        return int(text)
    except ValueError:
        raise AdapterLayoutError(
            f"{value!r} is not an integer minor-unit amount: the adapters refuse to "
            "round or reinterpret an amount from the canonical archive.")


def _amount(cents: int) -> str:
    """One target amount, rendered exactly from integer cents with a fixed two-place
    exponent. No float is built and no value is rounded: ``Decimal`` shifts the
    exponent, it does not approximate."""
    return str((Decimal(cents) / Decimal(100)).quantize(Decimal("0.01")))


def _journal(members: dict) -> dict:
    """``{entry_id: entry row with its ``lines``}`` in archive order.

    ``journal_entries.csv`` and ``journal_lines.csv`` both write in the order
    ``_ordered_entries`` chose (chronological, then by id), so the archive's own
    ordering is kept: the adapters do not re-sort the ledger.
    """
    entries: dict = {}
    for row in _rows(members["journal_entries.csv"]):
        entry_id = row["entry_id"]
        entry = entries[entry_id] = dict(row)
        entry["lines"] = []
    for line in _rows(members["journal_lines.csv"]):
        entry = entries.get(line["entry_id"])
        if entry is None:
            raise AdapterLayoutError(
                f"journal line {line['line_id']} names entry {line['entry_id']}, which "
                "this archive does not export: an adapter must not invent the entry it "
                "belongs to.")
        entry["lines"].append(line)
    for entry_id, entry in entries.items():
        if entry["lines"]:
            continue
        raise AdapterLayoutError(
            f"entry {entry_id} exports no lines: a journal entry with no split is not "
            "a transaction either target can represent.")
    return entries


# --- account naming ---------------------------------------------------------------


def _leaf_name(row: dict) -> str:
    """One target account name from the canonical label.

    A colon is the hierarchy separator in both target layouts, so a label that contains
    one is rewritten rather than silently splitting the account into a tree the books do
    not describe. The canonical label itself is never changed: it stays in
    ``chart_of_accounts.csv`` and in the mapping report's ``canonical_label`` column.
    """
    label = " ".join(str(row.get("label") or "").split())
    if not label:
        return str(row["code"])
    return label.replace(":", "-")


def _account_type_conflicts(chart: list) -> list:
    """Every direct parent/child pair in this chart that GnuCash's account-type rule rejects,
    as ``[(parent_row, child_row), ...]`` in chart order.

    Direct links only, because that is the relationship the archive records and the
    relationship the target enforces, and it keeps the refusal actionable: a deep chain names
    the one edge that changed families, not the whole subtree. A parent this chart does not
    export is skipped here — ``_account_paths`` refuses an invented parent with the message
    that names the missing code — and so is any account whose own category is not one of the
    five this adapter has a target type for, which ``_require_gnucash_account_types`` refuses
    as an unguessable account type rather than reporting it as a parent/child conflict. A
    parent link is never followed past one hop, so a cycle cannot loop this scan;
    ``_account_paths`` refuses the cycle.
    """
    by_code = {row["code"]: row for row in chart}
    conflicts: list = []
    for row in chart:
        parent_code = str(row.get("parent_code") or "")
        if not parent_code:
            continue
        parent = by_code.get(parent_code)
        allowed = GNUCASH_ALLOWED_PARENT_CATEGORIES.get(row["category"])
        if parent is None or allowed is None:
            continue
        if parent["category"] not in GNUCASH_ACCOUNT_TYPES:
            # The parent has no target account type at all, so there is no parent type to
            # compare against: that is the unguessable-category refusal, not a conflict.
            continue
        if parent["category"] not in allowed:
            conflicts.append((parent, row))
    return conflicts


def _require_gnucash_account_types(chart: list) -> None:
    """Refuse a chart whose nesting the target's own account tree cannot represent.

    This is the check the independent review asked for, and it is a refusal of *this target
    rendering*, not of the canonical archive: ``chart_of_accounts.csv`` stays valid and the
    M7-004 export still builds. What stops is the adapter, because the account file would
    write a child account whose type GnuCash's engine declares an invalid child of that
    parent, and an adapter that wrote it would be shipping a chart the target either rejects
    or silently re-types.
    """
    for row in chart:
        if row["category"] not in GNUCASH_ALLOWED_PARENT_CATEGORIES:
            raise AdapterLayoutError(
                f"account {row['code']} has category {row['category']!r}, which has no "
                "target account type: the adapters refuse to guess one.")
    conflicts = _account_type_conflicts(chart)
    if not conflicts:
        return
    detail = "; ".join(
        f"{child['code']} {child['label']!r} (category {child['category']}, target type "
        f"{GNUCASH_ACCOUNT_TYPES[child['category']]}) is nested under {parent['code']} "
        f"{parent['label']!r} (category {parent['category']}, target type "
        f"{GNUCASH_ACCOUNT_TYPES[parent['category']]})"
        for parent, child in conflicts)
    accepted = ", ".join(f"a {child} child under a {parent} parent"
                         for parent, child in GNUCASH_ACCEPTED_MIXED_TYPES)
    raise AdapterHierarchyError(
        f"{len(conflicts)} account(s) in this chart are nested in a type combination the "
        f"GnuCash account tree does not accept: {detail}. GnuCash's own rule "
        f"(xaccAccountTypesCompatible and xaccParentAccountTypesCompatibleWith, reviewed "
        f"{HIERARCHY_REVIEW_DATE}) accepts {accepted}, and an Equity child only under an "
        f"Equity parent: the rule does not require a child to match its parent, and this "
        f"adapter emits the legal mixed-type pairs with each account keeping its own type. "
        f"Fix the canonical chart — re-parent the account, or set its category through the "
        f"reviewed chart path — and preview the adapters again. Nothing was written; the "
        f"canonical archive itself is not refused.")


def _account_paths(chart: list) -> dict:
    """``{code: [root, ..., leaf]}`` for every chart account, keeping the archive's
    parent relationships. A parent outside the exported chart, or a parent cycle, is
    refused: the adapters will not invent an intermediate account to make a tree work. A
    parent/child pair whose account types GnuCash does not allow is refused the same way:
    the tree the archive describes is not a tree the target can hold."""
    by_code = {row["code"]: row for row in chart}
    _require_gnucash_account_types(chart)

    def path(code: str, seen: frozenset) -> list:
        if code in seen:
            raise AdapterLayoutError(
                f"account {code} is its own parent in this archive: the adapters will "
                "not invent a hierarchy to break the cycle.")
        row = by_code.get(code)
        if row is None:
            raise AdapterLayoutError(
                f"account {sorted(seen)[0]} names parent {code}, which this archive does "
                "not export: the adapters will not invent a parent account.")
        parent = str(row.get("parent_code") or "")
        if parent:
            return path(parent, seen | {code}) + [_leaf_name(row)]
        root = GNUCASH_CATEGORY_ROOTS[row["category"]][0]
        return [root, _leaf_name(row)]

    return {row["code"]: path(row["code"], frozenset()) for row in chart}


def _ancestor_codes(row: dict, chart: list) -> list:
    """The canonical parent codes above one chart account, nearest ancestor first.

    These are accounts the archive itself exports, each with its own code, label and
    history. They are named apart from the single category root the adapter creates, so the
    mapping report never claims that a real ledger account appeared out of the adapter."""
    by_code = {item["code"]: item for item in chart}
    codes: list = []
    seen: set = set()
    parent = str(row.get("parent_code") or "")
    while parent and parent not in seen:
        seen.add(parent)
        codes.append(parent)
        parent = str(by_code.get(parent, {}).get("parent_code") or "")
    return codes


def _unique_names(chart: list, paths: dict, separator: str) -> dict:
    """``{code: full target name}`` with every name used once, plus ``_segments``.

    GnuCash's account tree and QuickBooks' chart both key on the account name, so two
    accounts sharing a label would land on one target account and merge two ledger
    balances. The adapter disambiguates with the stable canonical code and records that
    it did, in the mapping report and the limitations file.

    A name is built from its parent's *unique* name, not from the raw labels in
    ``_account_paths``: if a parent had to be disambiguated, every account under it moves
    with it, so ``Full Account Name`` in the account file, in the transaction file and in
    the mapping report are the same string. ``_segments[code]`` is that name's own last
    segment, which is the leaf name the account and transaction files write in the
    separate ``Account Name`` column: one name, two columns, never two different names for
    one account. An underscore-prefixed key cannot collide with a canonical code.
    """
    by_code = {row["code"]: row for row in chart}
    names: dict = {}
    segments: dict = {}
    taken: dict = {}
    collisions: list = []

    def resolve(code: str, seen: frozenset) -> None:
        if code in names:
            return
        if code in seen:
            raise AdapterLayoutError(
                f"account {code} is its own parent in this archive: the adapters will "
                "not name an account below itself to break the cycle.")
        row = by_code[code]
        parent = str(row.get("parent_code") or "")
        if parent:
            if parent not in by_code:
                raise AdapterLayoutError(
                    f"account {code} names parent {parent}, which this archive does not "
                    "export: the adapters will not invent a parent account.")
            resolve(parent, seen | {code})
            prefix = names[parent]
        else:
            prefix = paths[code][0]
        segment = _leaf_name(row)
        candidate = separator.join([prefix, segment])
        if candidate in taken:
            segment = f"{segment} {code}"
            candidate = separator.join([prefix, segment])
            collisions.append(code)
        if candidate in taken:
            raise AdapterLayoutError(
                f"accounts {taken[candidate]} and {code} would both be named "
                f"{candidate!r} in the target book: the adapters refuse to merge two "
                "ledger accounts into one target account.")
        taken[candidate] = code
        names[code] = candidate
        segments[code] = segment

    for row in sorted(chart, key=lambda item: item["code"]):
        resolve(row["code"], frozenset())
    names["_collisions"] = collisions  # type: ignore[assignment]
    names["_segments"] = segments  # type: ignore[assignment]
    return names


def _flat_names(chart: list) -> dict:
    """QuickBooks names: the canonical leaf label, with the canonical code appended only
    where two accounts would otherwise share a name."""
    names: dict = {}
    taken: dict = {}
    collisions: list = []
    for row in sorted(chart, key=lambda item: item["code"]):
        code = row["code"]
        candidate = _leaf_name(row)
        if candidate in taken:
            candidate = f"{candidate} {code}"
            collisions.append(code)
        if candidate in taken:
            raise AdapterLayoutError(
                f"accounts {taken[candidate]} and {code} would both be named "
                f"{candidate!r} in the QuickBooks chart: the adapters refuse to merge "
                "two ledger accounts into one target account.")
        taken[candidate] = code
        names[code] = candidate
    names["_collisions"] = collisions  # type: ignore[assignment]
    return names


# --- GnuCash layouts --------------------------------------------------------------


def _created_grouping_accounts(chart: list, paths: dict) -> list:
    """The category grouping accounts this adapter creates, in the order the account file
    writes them: Assets, Liabilities, Equity, Income, Expenses, of those only the ones an
    exported account actually sits under.

    A canonical parent is **not** created here. It is a canonical account with its own
    code, label and history, and ``_gnucash_account_rows`` emits it exactly once as its own
    row. Naming it as adapter-created would tell a recipient that a bookkeeping account
    appeared out of the adapter, and writing it a second time as a grouping account would
    give the target book two accounts for one ledger account."""
    used = {paths[row["code"]][0] for row in chart}
    return [name for name, _type in GNUCASH_CATEGORY_ROOTS.values() if name in used]


def _gnucash_grouping_row(name: str, account_type: str) -> dict:
    """One category grouping account. It carries no canonical code and no postings."""
    return {
        "Type": account_type,
        "Full Account Name": name, "Account Name": name, "Account Code": "",
        "Description": f"{name} grouping account created by the adapter",
        "Notes": ("adapter grouping account: it carries no canonical ledger code and no "
                  "postings, and it exists so each account sits in the category tree "
                  "GnuCash's own multi-split example uses. A canonical parent is not "
                  "created here: it is emitted as its own account with its own code"),
        "Placeholder": "TRUE",
    }


def _gnucash_account_row(row: dict, names: dict) -> dict:
    """One canonical account, named by the unique name its own parent's tree produced."""
    code = row["code"]
    non_posting = str(row.get("posting_allowed")) == "false"
    notes = (f"canonical ledger code {code}; role {row.get('role')}; currency "
             f"{row.get('currency')}; source account id "
             f"{row.get('source_account_id') or 'none (chart-only role)'}; ")
    parent = str(row.get("parent_code") or "")
    if parent:
        notes += (f"canonical parent {parent} ({names[parent]}), which this file emits as "
                  "its own account with its own code rather than as an adapter grouping "
                  "account; ")
    notes += ("operational view with no posting-eligible lines, marked Placeholder so no "
              "transaction can be entered in it"
              if non_posting else "posting-eligible ledger account")
    return {
        "Type": GNUCASH_ACCOUNT_TYPES[row["category"]],
        "Full Account Name": names[code],
        "Account Name": names["_segments"][code],
        "Account Code": code,
        "Description": str(row.get("label") or ""),
        "Notes": notes,
        "Placeholder": "TRUE" if non_posting else "FALSE",
    }


def _gnucash_account_rows(chart: list, paths: dict, names: dict) -> list:
    """The account file: every grouping root first, then every canonical account exactly
    once, each one after its own parent.

    The roots are known from ``GNUCASH_CATEGORY_ROOTS``, so a canonical parent deeper in
    the tree is never looked up as if it were a root. Canonical accounts are emitted in an
    order where a parent precedes its children, so a deep hierarchy arrives as the tree the
    archive describes, and a parent that also has its own postings keeps its own row with
    its own code instead of being flattened into a grouping account.

    The type rule is re-checked here rather than trusted from ``_account_paths``, because
    this is the function that writes the ``Type`` column: an account file must not be able to
    ask GnuCash for a child type its parent cannot hold even when a caller hands in its own
    paths and names."""
    _require_gnucash_account_types(chart)
    by_code = {row["code"]: row for row in chart}
    rows: list = []
    for name, account_type in GNUCASH_CATEGORY_ROOTS.values():
        if name in {paths[row["code"]][0] for row in chart}:
            rows.append(_gnucash_grouping_row(name, account_type))

    emitted: set = set()

    def emit(code: str, seen: frozenset) -> None:
        if code in emitted:
            return
        if code in seen:
            raise AdapterLayoutError(
                f"account {code} is its own parent in this archive: the adapters will "
                "not write an account below itself to break the cycle.")
        parent = str(by_code[code].get("parent_code") or "")
        if parent:
            if parent not in by_code:
                raise AdapterLayoutError(
                    f"account {code} names parent {parent}, which this archive does not "
                    "export: the adapters will not invent a parent account.")
            emit(parent, seen | {code})
        emitted.add(code)
        rows.append(_gnucash_account_row(by_code[code], names))

    for row in sorted(chart, key=lambda item: item["code"]):
        emit(row["code"], frozenset())
    return rows


def _entry_description(entry: dict) -> str:
    """The transaction Description GnuCash's importer requires.

    The archive's own reason text is used when the entry has one; otherwise the first
    line's memo; otherwise the canonical identity, so the description is always a fact
    from the archive rather than an adapter-invented phrase.
    """
    reason = " ".join(str(entry.get("reason") or "").split())
    if reason:
        return reason
    for line in entry["lines"]:
        memo = " ".join(str(line.get("memo") or "").split())
        if memo:
            return memo
    return f"JE-{entry['entry_id']} {entry.get('entry_type') or 'entry'}"


def _ids(value) -> str:
    """One lineage id list, rendered as plain text: the archive stores it as JSON, a
    person reading a GnuCash note should not have to read JSON."""
    if value in (None, "", "[]"):
        return "-"
    if isinstance(value, (list, tuple)):
        items = list(value)
    else:
        try:
            parsed = json.loads(str(value))
        except (ValueError, TypeError):
            return str(value)
        if not isinstance(parsed, (list, tuple)):
            return str(parsed)
        items = list(parsed)
    return ", ".join(str(item) for item in items) or "-"


def _entry_notes(entry: dict) -> str:
    """The transaction-level Notes line: where the lineage the target layout cannot
    structurally carry is preserved as text."""
    return ("; ".join([
        f"canonical entry {entry['entry_id']}",
        f"event {entry.get('event_key') or '-'}",
        f"type {entry.get('entry_type') or '-'}",
        f"band {entry.get('band') or '-'}",
        f"status {entry.get('status') or '-'}",
        f"recorded_at {entry.get('recorded_at') or '-'}",
        f"actor {entry.get('actor') or '-'}",
        f"reverses {entry.get('reverses_entry_id') or '-'}",
        f"replaces {entry.get('replaces_entry_id') or '-'}",
        f"reversed_by {_ids(entry.get('reversed_by_entry_ids'))}",
        f"replaced_by {_ids(entry.get('replaced_by_entry_ids'))}",
        f"revision {entry.get('revision') or '-'}",
        f"sealed_at {entry.get('sealed_at') or '-'}",
        f"balance_only {entry.get('balance_only') or '-'}"
        f"{'/' + str(entry['balance_only_root_type']) if entry.get('balance_only_root_type') else ''}",
        f"source_refs {entry.get('source_refs') or '-'}",
    ]))


def _gnucash_transaction_rows(entries: dict, names: dict) -> tuple:
    """The multi-split transaction file, one consecutive block per canonical entry.

    GnuCash's documented multi-split rule is that the splits of one transaction occupy
    consecutive lines, and the manual allows repeating the transaction fields on every
    line ("you can repeat them if that makes csv preparation easier"). This adapter
    repeats them, because the code wiki's other documented grouping mechanism is the
    Transaction ID value, and a file that satisfies both readings cannot depend on which
    one a given build implements.
    """
    rows: list = []
    blocks: list = []
    for entry_id, entry in entries.items():
        lines = entry["lines"]
        description = _entry_description(entry)
        notes = _entry_notes(entry)
        transaction_id = f"JE-{entry_id}"
        signed_total = 0
        first = True
        for line in lines:
            signed = _cents(line["signed_cents"])
            signed_total += signed
            if line["code"] not in names:
                raise AdapterLayoutError(
                    f"journal line {line['line_id']} of entry {entry_id} posts to account "
                    f"{line['code']}, which chart_of_accounts.csv does not export: the "
                    "adapters would write a transaction into an account the account file "
                    "never creates.")
            rows.append({
                "Date": entry["economic_date"],
                "Transaction ID": transaction_id,
                "Number": str(entry_id),
                "Description": description,
                "Notes": notes if first else "",
                "Commodity/Currency": entry.get("currency") or "",
                "Memo": " ".join(
                    [f"line {line['line_id']}"]
                    + ([str(line["memo"])] if line.get("memo") else [])).strip(),
                "Full Account Name": names[line["code"]],
                # The same unique name's own segment, never the raw canonical label: a
                # disambiguated account must not appear under two different names in one
                # file. The archive's label stays in Description.
                "Account Name": names["_segments"][line["code"]],
                "Amount Num": _amount(signed),
                "Reconcile": "",
            })
            first = False
        if signed_total != 0:
            raise AdapterLayoutError(
                f"entry {entry_id} does not balance in the target layout: its splits "
                f"sum to {signed_total} cents. The canonical archive asserts a balanced "
                "entry before posting (M0_POSTING_RULES.md); an adapter that broke that "
                "invariant would be writing a book the app never posted.")
        blocks.append({
            "entry_id": entry_id, "transaction_id": transaction_id,
            "line_count": len(lines), "codes": [line["code"] for line in lines],
            "entry_type": entry.get("entry_type") or "",
            "band": entry.get("band") or "",
            "reverses_entry_id": entry.get("reverses_entry_id") or "",
            "replaces_entry_id": entry.get("replaces_entry_id") or "",
            "economic_date": entry["economic_date"],
            "signed_total_cents": signed_total,
            "debit_total_cents": _cents(entry.get("debit_total_cents")),
            "credit_total_cents": _cents(entry.get("credit_total_cents")),
        })
    return rows, blocks


# --- QuickBooks Online layouts ---------------------------------------------------


def _qbo_type(row: dict) -> tuple:
    """The QuickBooks ``Type`` value for one canonical account, and the basis for it.

    Only the values the cited Intuit article shows as sample rows are emitted. Everything
    else is left empty and named: Intuit's own chart-import step tells the owner to add
    the account types and detail types during import mapping, and inventing a
    vendor-specific label here would be the adapter guessing at a vendor's vocabulary.
    """
    category = row["category"]
    role = row["role"]
    if role == "asset_cash":
        return QBO_TYPE_CASH_AND_CASH_EQUIVALENTS, (
            "verified sample row: the cited Intuit chart-import article shows "
            "'Savings Account - Bank of America | Cash and cash equivalents | Savings'")
    if category == "income":
        return QBO_TYPE_INCOME, (
            "verified sample row: the cited Intuit chart-import article shows "
            "'Product Sales Revenue | Income | Sales of Product Income'")
    return "", NEEDS_HUMAN_MAPPING


def _qbo_account_rows(chart: list, names: dict) -> list:
    """The QuickBooks chart import file.

    Only posting-eligible accounts are emitted: a chart account with no posting-eligible
    lines would become an empty target account whose type the adapter would have to
    invent. Its exclusion is declared in the mapping report and the limitations file, so
    the fact is disclosed rather than vanished (V1_PORTABILITY acceptance 6's discipline
    applied to a mapping decision).
    """
    rows: list = []
    for row in sorted(chart, key=lambda item: item["code"]):
        if str(row.get("posting_allowed")) != "true":
            continue
        type_value, type_basis = _qbo_type(row)
        rows.append({
            "Account Name": names[row["code"]],
            "Type": type_value,
            "Detail Type": "",
            "Number": row["code"],
            "Currency": row.get("currency") or "",
        })
    return rows


def _qbo_journal_rows(entries: dict, names: dict, emitted: set) -> list:
    """The QuickBooks journal import file: exactly the six documented columns.

    ``Debits`` and ``Credits`` are the two columns Intuit's layout names, so a line fills
    one and leaves the other empty; the sum of each entry's Debits equals the sum of its
    Credits because the canonical entry balanced. The canonical entry id is the
    ``Journal No.`` and the canonical line id travels in ``Journal/Description``, because
    the documented layout names no other column a stable ID could occupy.
    """
    rows: list = []
    for entry_id, entry in entries.items():
        journal_no = f"JE-{entry_id}"
        description = _entry_description(entry)
        for line in entry["lines"]:
            account_name = names.get(line["code"])
            if account_name is None or account_name not in emitted:
                raise AdapterLayoutError(
                    f"journal line {line['line_id']} posts to {line['code']}, which this "
                    "adapter does not emit into the QuickBooks chart. Intuit's article "
                    "requires the account to exist before the journal imports, so the "
                    "adapters refuse to name an account the chart file does not create.")
            signed = _cents(line["signed_cents"])
            if signed == 0:
                raise AdapterLayoutError(
                    f"journal line {line['line_id']} carries a zero amount: the "
                    "documented QuickBooks layout has no way to represent a line that "
                    "changes nothing.")
            rows.append({
                "Journal No.": journal_no,
                "Journal Date": entry["economic_date"],
                "Account Name": account_name,
                "Journal/Description": f"{description} [canonical line {line['line_id']}]",
                "Debits": _amount(signed) if signed > 0 else "",
                "Credits": _amount(-signed) if signed < 0 else "",
            })
    return rows


# --- mapping and limitations reports ---------------------------------------------

_MAP_COLUMNS = (
    "target", "canonical_code", "canonical_label", "canonical_category", "canonical_role",
    "canonical_currency", "canonical_source_account_id", "canonical_parent_code",
    "canonical_posting_allowed", "target_account_name", "target_type", "target_type_basis",
    "target_detail_type", "target_detail_basis", "target_emitted", "target_notes")

_LIMITATION_COLUMNS = (
    "target", "field_or_fact", "status", "reason", "where_the_fact_remains",
    "source_citation")

_EXPOSURE_COLUMNS = (
    "entry_id", "event_key", "entry_type", "band", "economic_date",
    "revenue_account_codes", "revenue_credit_cents", "cash_account_codes",
    "debit_total_cents", "credit_total_cents", "duplicate_if_invoices_imported_cents",
    "source_refs")


def _mapping_rows(target: str, chart: list, paths: dict, gnucash_names: dict,
                  qbo_names: dict) -> list:
    """One row per canonical account: what the target file will hold for it, what it will
    hold blank, and why. This is the mapping report V1_PORTABILITY.md asks for."""
    rows: list = []
    for row in sorted(chart, key=lambda item: item["code"]):
        code = row["code"]
        non_posting = str(row.get("posting_allowed")) != "true"
        base = {
            "canonical_code": code, "canonical_label": row.get("label"),
            "canonical_category": row.get("category"), "canonical_role": row.get("role"),
            "canonical_currency": row.get("currency"),
            "canonical_source_account_id": row.get("source_account_id") or "",
            "canonical_parent_code": row.get("parent_code") or "",
            "canonical_posting_allowed": row.get("posting_allowed"),
        }
        if target == "gnucash":
            parents = _ancestor_codes(row, chart)
            notes = ("emitted as a Placeholder account: this book holds it as an "
                     "operational view and no journal line may post to it, so nothing "
                     "can be entered in it"
                     if non_posting else "posting-eligible account")
            notes += (f"; category grouping account the adapter created for it: "
                      f"{paths[code][0]}")
            if parents:
                notes += ("; canonical parents emitted as their own accounts with their "
                          "own codes: " + ", ".join(parents)
                          + ". Only the category root is created by the adapter.")
            rows.append({**base,
                         "target": "gnucash",
                         "target_account_name": gnucash_names[code],
                         "target_type": GNUCASH_ACCOUNT_TYPES[row["category"]],
                         "target_type_basis": ("GnuCash account type chosen from the "
                                               "canonical category; the documented account "
                                               "CSV header names a Type column"),
                         "target_detail_type": "",
                         "target_detail_basis": ("not applicable: the documented GnuCash "
                                                 "account header has no detail-type column"),
                         "target_emitted": "true",
                         "target_notes": notes})
        else:
            type_value, type_basis = _qbo_type(row)
            notes = ("not emitted: a chart account with no posting-eligible lines would "
                     "become an empty QuickBooks account whose type the adapter would "
                     "have to invent"
                     if non_posting else "emitted into the chart")
            if row.get("parent_code"):
                notes += ("; the canonical parent is "
                          f"{row['parent_code']}, but this adapter writes the leaf name "
                          "as a top-level account so the journal file can name exactly "
                          "the account the chart file creates")
            rows.append({**base,
                         "target": "quickbooks-online",
                         "target_account_name": qbo_names[code],
                         "target_type": type_value,
                         "target_type_basis": type_basis,
                         "target_detail_type": "",
                         "target_detail_basis": NEEDS_HUMAN_MAPPING,
                         "target_emitted": "false" if non_posting else "true",
                         "target_notes": notes})
    return rows


def _source_refs(entry: dict) -> list:
    raw = entry.get("source_refs") or ""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return parsed if isinstance(parsed, list) else []


def _receipt_exposure_rows(entries: dict, chart: list) -> list:
    """The warning made concrete: every cash-basis receipt posting the journal adapter
    carries, with the income it credited in exact cents.

    An owner who is tempted to import operational invoices into the same target book can
    read this file and see exactly which postings would be duplicated. It is a disclosure,
    not a permission: the adapter still refuses the combination, because naming the
    overlap is not the same as proving the whole lifecycle can be migrated.
    """
    income_codes = {row["code"] for row in chart if row["category"] == "income"}
    rows: list = []
    for entry_id, entry in entries.items():
        refs = _source_refs(entry)
        kinds = {str(ref.get("kind")) for ref in refs if isinstance(ref, dict)}
        if not kinds.intersection(RECEIPT_POSTING_SOURCE_KINDS):
            continue
        revenue_codes, revenue_cents, cash_codes = [], 0, []
        for line in entry["lines"]:
            signed = _cents(line["signed_cents"])
            if line["code"] in income_codes and signed < 0:
                revenue_codes.append(line["code"])
                revenue_cents += -signed
            elif signed > 0:
                cash_codes.append(line["code"])
        rows.append({
            "entry_id": entry_id, "event_key": entry.get("event_key") or "",
            "entry_type": entry.get("entry_type") or "", "band": entry.get("band") or "",
            "economic_date": entry["economic_date"],
            "revenue_account_codes": revenue_codes, "revenue_credit_cents": revenue_cents,
            "cash_account_codes": cash_codes,
            "debit_total_cents": _cents(entry.get("debit_total_cents")),
            "credit_total_cents": _cents(entry.get("credit_total_cents")),
            "duplicate_if_invoices_imported_cents": revenue_cents,
            "source_refs": entry.get("source_refs") or "",
        })
    return rows


# --- the mapping/limitations report ----------------------------------------------

#: ``source_citation`` is built from these ids so every limitation names the document
#: the layout was read from, and a recipient can re-check it.
_SOURCE_URLS = {row["id"]: row["url"] for row in SOURCES}


def _cite(*source_ids: str) -> str:
    return "; ".join(f"{source_id} <{_SOURCE_URLS[source_id]}>"
                     for source_id in source_ids)


ARCHIVE_REMAINS = "the approved M7-004 archive this adapter was built from"

#: The limitations that depend only on what the target layouts can hold, stated once
#: per target. ``_limitation_rows`` adds the rows that depend on this book's own facts.
_LAYOUT_LIMITATIONS = [
    ("gnucash", "journal entry lineage: reverses_entry_id, replaces_entry_id, "
                "reversed_by_entry_ids, replaced_by_entry_ids, revision", "text-only",
     "the documented CSV transaction layout has no linked-reversal, replacement or "
     "revision field. The values travel as text in the transaction Notes line, so a "
     "reader can see the correction chain, but GnuCash neither enforces nor displays "
     "it as a link: the target book shows a reversal as an ordinary opposite "
     "transaction.", ARCHIVE_REMAINS + " (journal_entries.csv, posting_lineage.csv)",
     _cite("gnucash-manual-trans-import", "gnucash-csv-wiki")),
    ("gnucash", "audit facts: recorded_at, sealed_at, actor, event_key, source_refs",
     "text-only",
     "the layout has no column for who recorded an entry, when it was sealed, which "
     "economic event it belongs to, or which record posted it. They are written into "
     "the transaction Notes line as text.", ARCHIVE_REMAINS + " (journal_entries.csv)",
     _cite("gnucash-manual-trans-import")),
    ("gnucash", "per-split reconciliation state and reconciled date", "left empty",
     "journal_lines.csv carries no per-line reconciliation state: this app reconciles "
     "a register as a whole (reconciliations.csv, reconciliation_reviews.csv), not an "
     "individual ledger line. The Reconcile column is therefore empty on every line "
     "and each imported split arrives unreconciled, to be reconciled again in GnuCash "
     "against the statement evidence the archive carries.",
     ARCHIVE_REMAINS + " (reconciliations.csv, reconciliation_reviews.csv, "
                       "statement_imports.csv)",
     _cite("gnucash-manual-trans-import")),
    ("gnucash", "reviewed opening balances", "posted as transactions instead",
     "GnuCash stores an account's opening balance as an account property, not as a "
     "transaction. The archive carries carried-in amounts as dated journal lines "
     "(band=opening) and balance-only bridge chains, and this adapter exports them as "
     "transactions exactly as the archive records them. The target book therefore shows "
     "the carried-in figures as transactions rather than in GnuCash's own opening-balance "
     "field; the reviewed anchor itself remains in the archive.",
     ARCHIVE_REMAINS + " (opening_balances.csv, journal_entries.csv band=opening)",
     _cite("gnucash-manual-trans-import")),
    ("gnucash", "account CSV columns Account Colour, Symbol, Namespace, Hidden, Tax Info",
     "column omitted",
     "the documented header names these columns, but this book records no colour, no "
     "commodity symbol, no namespace, no hidden flag and no tax option, so the adapter "
     "leaves the columns out of the file rather than shipping empty columns a reader "
     "could mistake for a decision.",
     "not recorded anywhere: this book holds no such fact",
     _cite("gnucash-account-csv-header")),
    ("gnucash", "transaction fields Void Reason, Action, Price/Rate, Amount with Sym, "
                "Transfer Account, Transfer Memo, Transfer Action, Transfer Reconciled",
     "column omitted",
     "this book has no voided transaction, no check action and no currency conversion "
     "to carry, and it models a transfer as two balanced ledger lines rather than a "
     "GnuCash transfer pair, which the multi-split layout already expresses as a "
     "Deposit and a Withdrawal.",
     ARCHIVE_REMAINS + " (journal_lines.csv)",
     _cite("gnucash-manual-trans-import", "gnucash-manual-trans-export")),
    ("gnucash", "operational receivable view account (posting_allowed false)",
     "emitted as a Placeholder account",
     "the account exists in this book as an operational view and no journal line may "
     "post to it. GnuCash has no such concept, so it is emitted as a Placeholder "
     "account: it appears in the account tree and no transaction can be entered in it. "
     "The receivable figures themselves stay in the archive's operational files.",
     ARCHIVE_REMAINS + " (invoices.csv, client_payments.csv, payment_applications.csv)",
     _cite("gnucash-account-csv-header")),
    ("gnucash", "account type compatibility in the account tree (parent type and child "
                "type)", "verified from the engine documentation; the account CSV import "
                         "is unverified",
     "GnuCash's engine names which account types may parent which: an Asset or Liability "
     "child accepts an Asset or Liability parent, an Income or Expense child accepts an "
     "Income or Expense parent, and an Equity child accepts only an Equity parent. The "
     "rule does not require a child to match its parent, so Asset under Liability, "
     "Liability under Asset, Income under Expense and Expense under Income are emitted "
     "with each account keeping its own canonical type; a pair outside the table is "
     "refused before any target file is written. Whether the account CSV importer "
     "enforces the same rule was not tested: no GnuCash was run in this slice, so the "
     "rule is applied as documented and the account import stays marked unverified "
     "rather than claimed.",
     ARCHIVE_REMAINS + " (chart_of_accounts.csv category and parent_code, "
                       "gnucash/account_mapping.csv target_type)",
     _cite("gnucash-engine-account-compatibility", "gnucash-manual-acct-types")),
    ("gnucash", "source evidence: original imports, issued invoice PDFs, payment "
                "evidence, statement files", "not representable",
     "neither the account layout nor the transaction layout has a field that can hold a "
     "file or its hash. The archive carries them as source members with their own "
     "SHA-256, and the adapter manifest repeats those hashes so the target book and the "
     "evidence can still be tied together by a reader.",
     ARCHIVE_REMAINS + " (evidence_manifest.csv and the source-evidence members)",
     _cite("gnucash-manual-trans-import")),
    ("gnucash", "coverage state and Partial coverage labels", "not representable",
     "GnuCash has no concept of which date ranges this book has statement evidence for. "
     "The adapter manifest states the coverage judgment the archive recorded, so the "
     "target book is never presented as more complete than the archive says it is.",
     ARCHIVE_REMAINS + " (statement_coverage.csv, coverage_reasons.csv, manifest)",
     _cite("gnucash-manual-trans-import")),
    ("quickbooks-online", "Detail Type for every account", "needs human mapping",
     "the chart import asks for a Detail Type for each account, and Intuit's own import "
     "step tells the owner to choose the account types and detail types during mapping. "
     "The adapter leaves the column empty rather than inventing a vendor-specific label.",
     "the owner chooses it in the import's Type/Detail Type step; the canonical category "
     "and role remain in " + ARCHIVE_REMAINS + " (chart_of_accounts.csv)",
     _cite("qbo-chart-import")),
    ("quickbooks-online", "Type for accounts that are not cash or income",
     "needs human mapping",
     "the cited Intuit article shows sample rows only for 'Cash and cash equivalents' "
     "and 'Income'. This book also has liability, equity and expense accounts, and the "
     "adapter does not guess Intuit's vocabulary for them: the Type column is left empty "
     "and the mapping report names each one.",
     "the owner chooses it in the import's Type/Detail Type step; the canonical category "
     "is in " + ARCHIVE_REMAINS + " (chart_of_accounts.csv)",
     _cite("qbo-chart-import")),
    ("quickbooks-online", "chart hierarchy (chart_of_accounts.csv parent_code)",
     "flattened to top-level accounts",
     "Intuit's chart import writes a subaccount as 'Parent: Sub Account' inside the "
     "Account Name column, and its journal import says a journal line must name a parent "
     "account or that 'Parent: Sub Account' string. The adapter uses the canonical leaf "
     "name as a top-level account so that the journal lines can name exactly the account "
     "the chart file creates; the parent relationship is reported in the mapping file.",
     ARCHIVE_REMAINS + " (chart_of_accounts.csv parent_code, qbo/account_mapping.csv)",
     _cite("qbo-chart-import", "qbo-journal-import")),
    ("quickbooks-online", "chart subaccount type compatibility",
     "not applicable and not verified",
     "this adapter writes every emitted account as a top-level QuickBooks account (see "
     "'chart hierarchy'), so it never creates a QuickBooks subaccount whose type would "
     "have to be compatible with its parent. QuickBooks' own subaccount type rule was not "
     "read from Intuit's documentation in this slice and is not claimed; the canonical "
     "category and parent code travel in the mapping file so the owner can decide the "
     "QuickBooks types themselves.",
     ARCHIVE_REMAINS + " (chart_of_accounts.csv category and parent_code, "
                       "qbo/account_mapping.csv canonical_parent_code)",
     _cite("qbo-chart-import")),
    ("quickbooks-online", "journal entry lineage: reverses_entry_id, replaces_entry_id, "
                          "reversed_by_entry_ids, replaced_by_entry_ids, revision, "
                          "recorded_at, sealed_at, actor, event_key, source_refs",
     "partly text-only, partly not representable",
     "the documented journal layout names six columns and no notes column. The canonical "
     "line id travels inside Journal/Description, so each line can be traced back to the "
     "archive. Nothing in that layout can hold a reversal link, a revision, an actor or a "
     "seal instant, so those facts are absent from the QuickBooks book entirely.",
     ARCHIVE_REMAINS + " (journal_entries.csv, posting_lineage.csv); the chain is also "
     "carried as text in the GnuCash transaction Notes",
     _cite("qbo-journal-import")),
    ("quickbooks-online", "account numbers", "instruction that conflicts with a column",
     "the chart import accepts a Number column, and the adapter fills it with the "
     "canonical ledger code for traceability. Intuit's journal-entry article requires "
     "account numbers to be turned off before journal entries are imported. The owner "
     "must keep numbering off (or delete the Number column) before the journal file is "
     "imported; the adapter does not decide that setting for them.",
     ARCHIVE_REMAINS + " (chart_of_accounts.csv code)",
     _cite("qbo-chart-import", "qbo-journal-import")),
    ("quickbooks-online", "multi-currency accounts", "instruction",
     "the Currency column only works when multi-currency is already turned on in the "
     "company. This book exports each account's own currency code, and a single-currency "
     "company will ignore or reject it.",
     ARCHIVE_REMAINS + " (chart_of_accounts.csv currency)",
     _cite("qbo-chart-import")),
    ("quickbooks-online", "per-line reconciliation state", "not representable",
     "the documented journal layout has no reconciliation column, and a journal entry "
     "import does not reconcile a bank line.",
     ARCHIVE_REMAINS + " (reconciliations.csv, reconciliation_reviews.csv)",
     _cite("qbo-journal-import")),
    ("quickbooks-online", "zero-amount journal lines", "refused",
     "the layout represents a line as a value in Debits or in Credits. A line that moves "
     "nothing cannot be written without inventing an amount, so the adapter refuses it.",
     ARCHIVE_REMAINS + " (journal_lines.csv)",
     _cite("qbo-journal-import")),
]

#: The invoice/customer rows: the layouts are recorded so the owner can judge the
#: feasibility, and no import file is produced, because no tested v1 migration strategy
#: makes an invoice import safe beside the cash-basis receipt postings.
_INVOICE_FEASIBILITY_LIMITATIONS = [
    ("gnucash", f"invoice import layout ({len(GNUCASH_INVOICE_FIELDS)} fields: "
                + ", ".join(GNUCASH_INVOICE_FIELDS) + ")", "documented, not emitted",
     REFUSED_MIGRATION_STRATEGIES[STRATEGY_BOTH]
     + " The layout is recorded here, not shipped: a posted GnuCash invoice must use an "
       "Accounts Receivable account type, and GnuCash's invoice import does not support "
       "credit notes, while this book records client credits, partial payments, "
       "retractions and superseded invoices. The adapter will not emit a file whose "
       "lifecycle it cannot prove.",
     ARCHIVE_REMAINS + " (invoices.csv, invoice_versions.csv, invoice_line_items.csv, "
                       "client_payments.csv, payment_applications.csv, "
                       "correction_credits.csv)",
     _cite("gnucash-manual-invoice-import")),
    ("gnucash", f"customer import layout ({len(GNUCASH_CUSTOMER_FIELDS)} fields: "
                + ", ".join(GNUCASH_CUSTOMER_FIELDS) + ")", "documented, not emitted",
     "the layout is recorded for the owner's feasibility decision, and a customer list "
     "exists only to serve an invoice import this adapter refuses to offer. Two facts "
     "this book holds do not fit it: GnuCash ignores a customer row with no billing "
     "address line, and this book's clients may hold only an email address.",
     ARCHIVE_REMAINS + " (clients.csv)",
     _cite("gnucash-manual-customer-import")),
    ("gnucash", "invoice line quantity and price", "not representable from canonical facts",
     "the invoice layout prices a line as quantity x price. This book records a service "
     "line as allocated hours and an exact line total in cents, and a mileage line as an "
     "entered-miles snapshot with no rate on the invoice at all. Filling quantity and "
     "price would mean inventing a unit price the archive does not hold.",
     ARCHIVE_REMAINS + " (invoice_line_items.csv, mileage_trips.csv, rates.csv)",
     _cite("gnucash-manual-invoice-import")),
    ("quickbooks-online", "invoice and customer import", "not verified, not offered",
     "only the chart-of-accounts and journal-entry QuickBooks layouts were read from "
     "Intuit's documentation in this slice. No QuickBooks invoice layout was verified, "
     "and no QuickBooks invoice file is emitted, because the same duplicate-revenue "
     "refusal applies and the adapter will not ship a layout it has not read.",
     ARCHIVE_REMAINS + " (invoices.csv, clients.csv)",
     _cite("qbo-journal-import", "qbo-chart-import")),
]


def _limitation_rows(chart: list, entries: dict, trial: list, invoices: list,
                     line_items: list, clients: list, qbo_accounts: list,
                     gnucash_names: dict, qbo_names: dict) -> list:
    """The mapping/limitations report V1_PORTABILITY.md asks for.

    The first block is what each target layout structurally cannot hold. The second
    block is what this particular book adds: the accounts whose QuickBooks type had to
    be left blank, the accounts whose names collided, the operational view account, the
    receipt postings an invoice import would duplicate, and the refusal itself.
    """
    rows = [{"target": target, "field_or_fact": fact, "status": status,
             "reason": reason, "where_the_fact_remains": remains,
             "source_citation": citation}
            for target, fact, status, reason, remains, citation
            in _LAYOUT_LIMITATIONS + _INVOICE_FEASIBILITY_LIMITATIONS]

    blank_type = [row for row in qbo_accounts if not row["Type"]]
    if blank_type:
        rows.append({
            "target": "quickbooks-online",
            "field_or_fact": "Type left blank for "
                             + ", ".join(row["Number"] for row in blank_type),
            "status": "needs human mapping",
            "reason": NEEDS_HUMAN_MAPPING,
            "where_the_fact_remains": ARCHIVE_REMAINS + " (chart_of_accounts.csv "
                                      "category, role)",
            "source_citation": _cite("qbo-chart-import")})
    collisions = sorted(set(gnucash_names["_collisions"]) | set(qbo_names["_collisions"]))
    if collisions:
        rows.append({
            "target": "both",
            "field_or_fact": "account name collisions resolved with the canonical code: "
                             + ", ".join(collisions),
            "status": "renamed in the target",
            "reason": "both targets key an account by name. Two canonical accounts with "
                      "the same label would merge into one target account and add their "
                      "balances together, so the adapter appends the stable canonical "
                      "code to the second name and reports both names in the mapping "
                      "file. The canonical label itself is unchanged.",
            "where_the_fact_remains": ARCHIVE_REMAINS + " (chart_of_accounts.csv label)",
            "source_citation": _cite("gnucash-account-csv-header", "qbo-chart-import")})
    colon_labels = sorted(row["code"] for row in chart if ":" in str(row.get("label") or ""))
    if colon_labels:
        rows.append({
            "target": "both",
            "field_or_fact": "canonical labels containing a colon: "
                             + ", ".join(colon_labels),
            "status": "rewritten in the target name",
            "reason": "a colon is the hierarchy separator in both target layouts, so a "
                      "label containing one would silently create a parent account this "
                      "book does not describe. The colon is replaced with a hyphen in the "
                      "target name only.",
            "where_the_fact_remains": ARCHIVE_REMAINS + " (chart_of_accounts.csv label)",
            "source_citation": _cite("gnucash-account-csv-header", "qbo-chart-import")})
    non_posting = sorted(row["code"] for row in chart
                         if str(row.get("posting_allowed")) != "true")
    if non_posting:
        rows.append({
            "target": "quickbooks-online",
            "field_or_fact": "chart accounts not emitted: " + ", ".join(non_posting),
            "status": "excluded and declared",
            "reason": "a chart account with no posting-eligible lines would become an "
                      "empty QuickBooks account whose type the adapter would have to "
                      "invent. The exclusion is stated here rather than left silent.",
            "where_the_fact_remains": ARCHIVE_REMAINS + " (chart_of_accounts.csv, "
                                      "gnucash/accounts.csv as a Placeholder account)",
            "source_citation": _cite("qbo-chart-import", "gnucash-account-csv-header")})
    if invoices:
        rows.append({
            "target": "both",
            "field_or_fact": f"{len(invoices)} operational invoice(s) and "
                             f"{len(line_items)} invoice line item(s) in the archive",
            "status": "not imported",
            "reason": "the journal-only strategy is the only strategy this adapter "
                      "offers, so the operational invoice records stay in the archive "
                      "and never enter the target book. "
                      + REFUSED_MIGRATION_STRATEGIES[STRATEGY_BOTH],
            "where_the_fact_remains": ARCHIVE_REMAINS + " (invoices.csv, "
                                      "invoice_line_items.csv, client_payments.csv)",
            "source_citation": _cite("gnucash-manual-invoice-import",
                                     "qbo-journal-import")})
    if clients:
        rows.append({
            "target": "both",
            "field_or_fact": f"{len(clients)} client(s) in the archive",
            "status": "not imported",
            "reason": "a customer list in the target book exists to bill against, and "
                      "billing records are not imported. Keeping the clients out is what "
                      "prevents a target book that looks like it can invoice a client "
                      "whose invoices were never migrated.",
            "where_the_fact_remains": ARCHIVE_REMAINS + " (clients.csv)",
            "source_citation": _cite("gnucash-manual-customer-import")})
    rows.append({
        "target": "both",
        "field_or_fact": "whole-book migration claim",
        "status": "refused",
        "reason": "V1_PORTABILITY.md: 'never claim a complete target migration merely "
                  "because a CSV uploads.' What this adapter can and cannot claim is "
                  "written plainly in the manifest and in ADAPTERS.md, and the import "
                  "itself is run outside this app.",
        "where_the_fact_remains": "adapter-manifest.json and ADAPTERS.md in this package",
        "source_citation": "V1_PORTABILITY.md"})
    return rows


def _totals(entries: dict, trial: list, trial_totals: list, exposure: list) -> dict:
    """The control totals of the adapter output, in exact integer cents.

    Every figure is computed twice when the archive states it twice: the adapter sums
    its own rendered lines and compares with the archive's own declared totals, and a
    disagreement is refused before any file is written.
    """
    entry_count = len(entries)
    line_count = sum(len(entry["lines"]) for entry in entries.values())
    multi_split = sum(1 for entry in entries.values() if len(entry["lines"]) > 2)
    reversal_count = sum(1 for entry in entries.values()
                         if entry.get("reverses_entry_id") or entry.get("replaces_entry_id"))
    opening_entries = sum(1 for entry in entries.values() if entry.get("band") == "opening")
    rendered_debit = sum(_cents(line["signed_cents"]) for entry in entries.values()
                         for line in entry["lines"] if _cents(line["signed_cents"]) > 0)
    rendered_credit = sum(-_cents(line["signed_cents"]) for entry in entries.values()
                          for line in entry["lines"] if _cents(line["signed_cents"]) < 0)
    unbalanced = [entry_id for entry_id, entry in entries.items()
                  if sum(_cents(line["signed_cents"]) for line in entry["lines"]) != 0]
    if unbalanced:
        raise AdapterLayoutError(
            f"entries {', '.join(sorted(unbalanced))} do not balance to zero cents in the "
            "rendered splits. The canonical archive asserts a balanced entry before "
            "posting (M0_POSTING_RULES.md); an adapter that broke that invariant would be "
            "writing a book this app never posted.")
    declared_debit = sum(_cents(entry.get("debit_total_cents")) for entry in entries.values())
    declared_credit = sum(_cents(entry.get("credit_total_cents")) for entry in entries.values())
    if rendered_debit != declared_debit or rendered_credit != declared_credit:
        raise AdapterLayoutError(
            f"the adapter's own rendered amounts ({rendered_debit} debit / "
            f"{rendered_credit} credit cents) do not equal the totals the archive "
            f"declares for the same entries ({declared_debit} / {declared_credit}): the "
            "adapters were not built.")
    # The archive's own trial balance is the target a clean import has to reproduce, so
    # the adapter checks its rendered lines against it two ways: the side totals, and
    # each account's net of the same lines.
    per_line: dict = {}
    for entry in entries.values():
        for line in entry["lines"]:
            per_line[line["code"]] = per_line.get(line["code"], 0) + _cents(line["signed_cents"])
    for row in trial:
        net = per_line.get(row["code"], 0)
        if net != _cents(row["ending_debit_cents"]) - _cents(row["ending_credit_cents"]):
            raise AdapterLayoutError(
                f"account {row['code']} nets {net} cents from the exported journal lines "
                f"but the archive's own trial balance says "
                f"{_cents(row['ending_debit_cents']) - _cents(row['ending_credit_cents'])}: "
                "the adapters were not built from a self-consistent archive.")
    ending_debit = sum(_cents(row["ending_debit_cents"]) for row in trial)
    ending_credit = sum(_cents(row["ending_credit_cents"]) for row in trial)
    declared_ending = next((row for row in trial_totals if row.get("band") == "ending"), None)
    if (declared_ending is not None
            and (ending_debit != _cents(declared_ending.get("debit_cents"))
                 or ending_credit != _cents(declared_ending.get("credit_cents")))):
        raise AdapterLayoutError(
            "the trial balance rows in the archive do not add up to the ending totals the "
            f"archive declares ({ending_debit}/{ending_credit} against "
            f"{declared_ending.get('debit_cents')}/{declared_ending.get('credit_cents')}): "
            "the adapters were not built from a self-consistent archive.")
    net_debit = sum(_cents(row["debit_balance_cents"]) for row in trial)
    net_credit = sum(_cents(row["credit_balance_cents"]) for row in trial)
    if net_debit != net_credit:
        raise AdapterLayoutError(
            f"the archive's trial balance does not net to a balanced book "
            f"({net_debit} debit against {net_credit} credit): the adapters were not built.")
    return {
        "entries": entry_count,
        "journal_lines": line_count,
        "multi_split_entries": multi_split,
        "reversal_or_replacement_entries": reversal_count,
        "opening_band_entries": opening_entries,
        "rendered_debit_cents": rendered_debit,
        "rendered_credit_cents": rendered_credit,
        "declared_debit_cents": declared_debit,
        "declared_credit_cents": declared_credit,
        "unbalanced_entries": 0,  # every entry was checked; an unbalanced one raised
        "entries_checked_for_balance": entry_count,
        "trial_balance_ending_debit_cents": ending_debit,
        "trial_balance_ending_credit_cents": ending_credit,
        "trial_balance_net_debit_cents": net_debit,
        "trial_balance_net_credit_cents": net_credit,
        "receipt_postings_carried": len(exposure),
        "receipt_revenue_credit_cents": sum(row["revenue_credit_cents"]
                                            for row in exposure),
        "duplicate_if_invoices_imported_cents": sum(
            row["duplicate_if_invoices_imported_cents"] for row in exposure),
    }


# --- what the package says about itself -------------------------------------------

#: The adapter never upgrades a layout check into an import claim. These flags are
#: written into the manifest and ADAPTERS.md, and nothing in this module can set them:
#: an import is run outside this app, by a person, against a real target program. The
#: account-type rule in ``GNUCASH_ALLOWED_PARENT_CATEGORIES`` is read from GnuCash's engine
#: documentation, so the account-file import is named apart here: no account CSV was imported
#: here, and the rule stays a documented rule until someone runs the import.
ADAPTER_CLAIMS = {
    "gnucash_import_executed_by_this_app": False,
    "gnucash_import_verified_by_this_app": False,
    "gnucash_account_import_executed_by_this_app": False,
    "gnucash_account_import_verified_by_this_app": False,
    "quickbooks_online_import_executed_by_this_app": False,
    "quickbooks_online_import_verified_by_this_app": False,
    "invoice_import_offered": False,
    "whole_book_migration_claimed": False,
    "target_files_are_the_source_of_truth": False,
}


def _archive_echo(built_archive: dict) -> dict:
    """The approved archive this adapter was derived from, as the adapter manifest
    records it: the identity, the digests, the coverage judgment and the approval."""
    manifest = built_archive["manifest"]
    digests = manifest.get("digests") or {}
    return {
        "archive_version": manifest.get("schema_version"),
        "archive_kind": manifest.get("archive_kind"),
        "package": manifest.get("package"),
        "archive_filename": built_archive.get("filename"),
        "archive_sha256": _sha(built_archive["bytes"]),
        "generated_at": manifest.get("generated_at"),
        "timezone": manifest.get("timezone"),
        "basis": manifest.get("basis"),
        "mode": manifest.get("mode"),
        "knowledge_as_of": manifest.get("knowledge_as_of"),
        "economic_window": manifest.get("economic_window"),
        "money": manifest.get("money"),
        "selection_digest": digests.get("selection_digest"),
        "records_digest": digests.get("records_digest"),
        "evidence_digest": digests.get("evidence_digest"),
        "approval": manifest.get("approval"),
        "coverage": manifest.get("coverage"),
        "trial_balance_totals": manifest.get("trial_balance_totals"),
        "ledger": manifest.get("ledger"),
    }


def _environment_echo(target_environment) -> dict:
    """The target-program facts the caller states, echoed without being believed.

    The caller (an operator, or the orchestrator running a clean synthetic import) can
    record what it saw — a GnuCash version, or the absence of a QuickBooks test company.
    This module copies those facts into the manifest and keeps its own claims false, so a
    reader can tell the difference between what the adapter verified and what someone else
    reported.
    """
    if target_environment is None:
        return {"reported_by": None, "facts": {}, "claims": dict(ADAPTER_CLAIMS)}
    if not isinstance(target_environment, dict):
        raise AdapterInputError(
            "a target environment must be a mapping of target name to the facts the "
            "caller observed; anything else cannot be recorded honestly.")
    facts: dict = {}
    for target, value in sorted(target_environment.items()):
        if not isinstance(target, str) or not isinstance(value, dict):
            raise AdapterInputError(
                f"the target environment entry {target!r} must map a target name to a "
                "mapping of observed facts.")
        facts[target] = {str(key): canonical._cell(value[key]) for key in sorted(value)}
    return {"reported_by": "the caller that requested these adapters", "facts": facts,
            "claims": dict(ADAPTER_CLAIMS)}


def _adapter_filename(assembled: dict) -> str:
    """The name the owner's browser saves for the target-adapter package: what
    it is, which archive window it was built from."""
    window = assembled["archive"].get("economic_window") or {}
    return (f"books-target-adapters-"
            f"{window.get('start', 'unknown')}-to-{window.get('end', 'unknown')}.zip")


def _manifest(assembled: dict) -> dict:
    """adapter-manifest.json: what was built, from which approved archive, under which
    strategy, with which totals, and what it explicitly does not claim."""
    members = assembled["members"]
    files = [{"path": name, "kind": "adapter-csv", "sha256": _sha(members[name][1]),
              "bytes": len(members[name][1]), "rows": _rows_of(members[name][1])}
             for name in assembled["member_order"]]
    return {
        "adapter_version": ADAPTER_VERSION,
        "adapter_module": "core.export_adapters",
        "generated_by": "generated from an approved M7-004 archive; adapters are not a "
                        "second source of truth (V1_PORTABILITY.md)",
        "source_review_date": SOURCE_REVIEW_DATE,
        "sources": SOURCES,
        "archive": assembled["archive"],
        "strategy": assembled["strategy"],
        "available_migration_strategies": list(AVAILABLE_MIGRATION_STRATEGIES),
        "refused_migration_strategies": dict(REFUSED_MIGRATION_STRATEGIES),
        "invoice_customer_feasibility": {
            "status": "documented, not offered",
            "gnucash_invoice_fields": list(GNUCASH_INVOICE_FIELDS),
            "gnucash_customer_fields": list(GNUCASH_CUSTOMER_FIELDS),
            "quickbooks_invoice_layout_verified": False,
            "reason": REFUSED_MIGRATION_STRATEGIES[STRATEGY_BOTH],
        },
        "targets": {
            "gnucash": {
                "account_columns": list(GNUCASH_ACCOUNT_COLUMNS),
                "transaction_columns": list(GNUCASH_TRANSACTION_COLUMNS),
                "import_field_map": GNUCASH_IMPORT_FIELD_MAP,
                "account_type_rule": account_type_rule(),
                "created_grouping_accounts": _created_grouping_accounts(
                    assembled["chart"], assembled["paths"]),
                "multi_split_grouping": "Transaction ID names the canonical entry id "
                                        "(JE-<entry_id>) and the splits of one entry "
                                        "occupy consecutive lines",
                "members": [GNUCASH_ACCOUNTS_MEMBER, GNUCASH_TRANSACTIONS_MEMBER,
                            GNUCASH_ACCOUNT_MAP_MEMBER],
            },
            "quickbooks-online": {
                "account_columns": list(QBO_ACCOUNT_COLUMNS),
                "journal_columns": list(QBO_JOURNAL_COLUMNS),
                "import_order": [QBO_ACCOUNTS_MEMBER, QBO_JOURNALS_MEMBER],
                "import_order_reason": "Intuit's journal-entry article requires the "
                                       "accounts to already exist in the chart",
                "members": [QBO_ACCOUNTS_MEMBER, QBO_JOURNALS_MEMBER,
                            QBO_ACCOUNT_MAP_MEMBER],
            },
        },
        "totals": assembled["totals"],
        "files": files,
        "file_count": len(files),
        "member_order": list(assembled["member_order"]),
        "limitation_rows": len(assembled["limitation_rows"]),
        "receipt_postings_disclosed": len(assembled["receipt_exposure"]),
        "target_environment": assembled["target_environment"],
        "claims": dict(ADAPTER_CLAIMS),
    }


def _readme(assembled: dict) -> str:
    """ADAPTERS.md: the instructions a person follows, and the warnings they must read
    before importing anything."""
    archive = assembled["archive"]
    totals = assembled["totals"]
    window = archive.get("economic_window") or {}
    strategy = assembled["strategy"]
    environment = assembled["target_environment"]
    lines = [
        "# Target adapters: GnuCash and QuickBooks Online",
        "",
        f"Adapter version: `{ADAPTER_VERSION}`. Built from the approved M7-004 archive "
        f"`{archive.get('archive_filename')}` (SHA-256 `{archive.get('archive_sha256')}`), "
        f"whose selection digest is `{archive.get('selection_digest')}`. Economic window: "
        f"{window.get('start')} through {window.get('end')}. Basis: {archive.get('basis')}.",
        "",
        archive.get("money") or canonical.CENTS_NOTE,
        "",
        "## Read this before importing",
        "",
        "- These files are **adapters**, not the book of record. The canonical record is",
        "  the M7-004 archive this package was built from; its manifest hashes and the",
        "  selection digest the owner approved are recorded in `adapter-manifest.json`.",
        f"- **Migration strategy: `{strategy['chosen']}`.** The target book is the posted",
        "  cash-basis ledger. No operational invoice is imported, so no client money",
        "  exists twice in the target book.",
        "- `invoices-only` and `journal-and-invoices` are **refused**, not offered:",
        "",
    ] + [f"  - `{name}`: {reason}" for name, reason in REFUSED_MIGRATION_STRATEGIES.items()] + [
        "",
        f"- `duplicate_revenue_exposure.csv` lists the {totals['receipt_postings_carried']} "
        "cash-basis receipt posting(s) this package carries and the income each one",
        f"  credited ({totals['receipt_revenue_credit_cents']} cents in total). Importing",
        "  operational invoices into the same target book would duplicate exactly that",
        "  amount. Naming the overlap is a warning, not permission: the adapter still",
        "  refuses the combination, because the invoice lifecycle this book records",
        "  (partial payments, client credits, funded corrections and retractions, vendor",
        "  refunds, legacy externally settled invoices) has no tested migration strategy.",
        "- The GnuCash invoice and customer import layouts are documented in",
        "  `adapter_limitations.csv` and in the manifest for the owner's feasibility",
        "  decision. **No invoice or customer import file is emitted, and no invoice",
        "  import is claimed safe.**",
        "- Neither target can hold this book's correction links, seal instants, actors,",
        "  reconciliation state, coverage labels or evidence files. Every one of those",
        "  gaps is listed in `adapter_limitations.csv` with where the fact still lives.",
        f"- GnuCash's account tree has a parent/child account-type rule, read from the",
        f"  engine documentation on {HIERARCHY_REVIEW_DATE}. A child is **not** required to",
        "  match its parent: an Asset or Liability child under an Asset or Liability parent,",
        "  and an Income or Expense child under an Income or Expense parent, are emitted with",
        "  each account keeping its own canonical type; an Equity child accepts only an",
        "  Equity parent. A chart that nests a pair outside that rule is **refused**: no file",
        "  is written rather than a chart GnuCash would reject or silently re-type. Fix the",
        "  canonical chart and build again. The account CSV import itself was not run here,",
        "  so it stays marked unverified.",
        "",
        "## Import order",
        "",
        "### GnuCash",
        "",
        "1. `gnucash/accounts.csv` first, so the account tree exists.",
        "2. `gnucash/transactions.csv` with the CSV importer in **multi-split** mode.",
        "   Map the columns exactly as `adapter-manifest.json` records them",
        "   (`Amount Num` to **Deposit**, `Full Account Name` to **Account**,",
        "   `Transaction ID` to the multi-split Transaction ID). A negative `Amount Num`",
        "   is a withdrawal, a positive one a deposit; the splits of one entry share a",
        "   Transaction ID and are consecutive lines, and each entry's splits sum to zero.",
        "3. Check the target trial balance against `../trial_balance.csv` in the archive.",
        "",
        "### QuickBooks Online",
        "",
        "1. `qbo/accounts.csv` first: Intuit's journal-entry import requires the accounts",
        "   to already exist. The **Type** and **Detail Type** columns are deliberately",
        "   blank for most accounts: Intuit's own import step asks the owner to choose",
        "   them, and the adapter does not guess a vendor's vocabulary.",
        "2. `qbo/journal_entries.csv`, with account numbering turned off as Intuit's",
        "   article requires.",
        "3. Check the target trial balance against `../trial_balance.csv` in the archive.",
        "",
        "## What this package does not claim",
        "",
    ] + [f"- `{key}: {value}`" for key, value in sorted(ADAPTER_CLAIMS.items())] + [
        "",
        "An import is run by a person, outside this app, against the real target program.",
        "The target-program facts the caller reported when generating this package are",
        "echoed below exactly as they were stated; they are not verified by this module.",
        "",
        "## Target environment as reported",
        "",
        f"- reported by: {environment['reported_by'] or 'nobody: no environment was stated'}",
    ]
    for target, facts in environment["facts"].items():
        lines.append(f"- `{target}`: " + ", ".join(f"{key}={value or '-'}"
                                                   for key, value in facts.items()))
    if not environment["facts"]:
        lines.append("- no target program facts were reported")
    lines += [
        "",
        "## Control totals in exact cents",
        "",
        f"- journal entries adapted: {totals['entries']} "
        f"({totals['multi_split_entries']} with more than two splits, "
        f"{totals['reversal_or_replacement_entries']} reversal or replacement entries, "
        f"{totals['opening_band_entries']} carried-in `opening` band entries)",
        f"- journal lines: {totals['journal_lines']}",
        f"- rendered debits: {totals['rendered_debit_cents']} cents; rendered credits: "
        f"{totals['rendered_credit_cents']} cents; every entry balances to zero",
        f"- archive trial balance ending totals: {totals['trial_balance_ending_debit_cents']} "
        f"debit / {totals['trial_balance_ending_credit_cents']} credit cents",
        f"- limitations recorded: {len(assembled['limitation_rows'])}",
        "",
        "`ADAPTERS.md` is written by `core.export_adapters`; the numbers above are the",
        "same numbers in `adapter-manifest.json`.",
        "",
    ]
    return "\n".join(lines)


# --- rendering -------------------------------------------------------------------


def _csv(name: str, header: tuple, rows: list) -> tuple:
    """One UTF-8 CSV member with an explicit header and CRLF line endings (RFC 4180),
    the same rendering discipline the canonical archive uses."""
    seen: set = set()
    for column in header:
        if column in seen:
            raise AdapterLayoutError(
                f"{name} repeats the column {column!r}: a target file names each field "
                "once.")
        seen.add(column)
    for row in rows:
        missing = [column for column in header if column not in row]
        extra = [key for key in row if key not in header]
        if missing or extra:
            raise AdapterLayoutError(
                f"{name} would write a row that does not match its header: missing "
                f"{missing}, unexpected {extra}.")
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(list(header))
    for row in rows:
        writer.writerow([canonical._cell(row[column]) for column in header])
    return (name, buffer.getvalue().encode("utf-8"))


def _rows_of(payload: bytes) -> int:
    return max(payload.count(b"\r\n") - 1, 0)


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _zip_bytes(members: list, generated_at: str) -> bytes:
    """The adapter package. Every entry carries the archive's own generation instant,
    so rebuilding the adapters from the same approved archive is byte-identical
    (V1_PORTABILITY.md acceptance 3)."""
    stamp = canonical._zip_timestamp(generated_at)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as package:
        seen: set = set()
        for name, payload in members:
            canonical._require_member_name(name)
            if name in seen:
                raise AdapterLayoutError(f"the adapter package would write {name!r} twice.")
            seen.add(name)
            info = zipfile.ZipInfo(name, date_time=stamp)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            info.create_system = 3
            package.writestr(info, payload)
    return buffer.getvalue()
