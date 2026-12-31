"""M4-001 chart-of-accounts seeding (structure/reference roles only).

Controlling documents: M4_001_TICKET.md, M0_CHART_OF_ACCOUNTS.md,
M0_ACCOUNTING_CONTRACT.md, M0_CUTOVER_CONTRACT.md, V1_PORTABILITY.md.

Seeding creates stable ledger accounts and links each business-owned real
account to its own ledger account. It never creates opening balances, postings,
or journal lines (that is M4-002). It is repeatable and never overwrites an
existing account's owner-edited label, parent or active state. Personal accounts
are deliberately given no business ledger account.
"""
from .models import (
    CURRENCY_USD,
    FinancialAccount,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    ACCOUNT_TYPE_CREDIT_CARD,
    LEDGER_CATEGORY_ASSET,
    LEDGER_CATEGORY_EQUITY,
    LEDGER_CATEGORY_EXPENSE,
    LEDGER_CATEGORY_INCOME,
    LEDGER_CATEGORY_LIABILITY,
    LEDGER_ROLE_ASSET_CASH,
    LEDGER_ROLE_ASSET_RECEIVABLE_VIEW,
    LEDGER_ROLE_EQUITY_CONTRIBUTION,
    LEDGER_ROLE_EQUITY_DRAW,
    LEDGER_ROLE_EQUITY_OPENING,
    LEDGER_ROLE_EXPENSE,
    LEDGER_ROLE_INCOME_INTEREST,
    LEDGER_ROLE_INCOME_MILEAGE, LEDGER_ROLE_INCOME_REIMBURSEMENT,
    LEDGER_ROLE_INCOME_SERVICE,
    LEDGER_ROLE_LIABILITY_CARD,
    LEDGER_ROLE_LIABILITY_CLIENT_CREDIT,
    ExpenseCategory,
)

# Fixed chart roles with stable codes. Opening Equity is kept separate from
# income, expense and routine owner funding. Operational A/R is present as a
# reference account but is not posting-eligible.
STARTER_CHART = [
    {"code": "1200", "label": "Accounts Receivable (operational view)",
     "category": LEDGER_CATEGORY_ASSET, "role": LEDGER_ROLE_ASSET_RECEIVABLE_VIEW,
     "posting_allowed": False},
    {"code": "2100", "label": "Client Credits",
     "category": LEDGER_CATEGORY_LIABILITY, "role": LEDGER_ROLE_LIABILITY_CLIENT_CREDIT},
    {"code": "3000", "label": "Opening Equity",
     "category": LEDGER_CATEGORY_EQUITY, "role": LEDGER_ROLE_EQUITY_OPENING},
    {"code": "3100", "label": "Owner Contributions",
     "category": LEDGER_CATEGORY_EQUITY, "role": LEDGER_ROLE_EQUITY_CONTRIBUTION},
    {"code": "3200", "label": "Owner Draws",
     "category": LEDGER_CATEGORY_EQUITY, "role": LEDGER_ROLE_EQUITY_DRAW},
    {"code": "4000", "label": "Service Revenue",
     "category": LEDGER_CATEGORY_INCOME, "role": LEDGER_ROLE_INCOME_SERVICE},
    {"code": "4100", "label": "Client Reimbursements",
     "category": LEDGER_CATEGORY_INCOME, "role": LEDGER_ROLE_INCOME_REIMBURSEMENT},
    {"code": "4110", "label": "Client Mileage Income",
     "category": LEDGER_CATEGORY_INCOME, "role": LEDGER_ROLE_INCOME_MILEAGE},
    {"code": "4200", "label": "Interest Income",
     "category": LEDGER_CATEGORY_INCOME, "role": LEDGER_ROLE_INCOME_INTEREST},
]

_EXPENSE_CODES = {
    "Supplies & Small Equipment": "5000",
    "Software & Online Services": "5010",
    "Professional Certifications & Dues": "5020",
    "Education & Training": "5030",
    "Travel": "5040",
    "Vehicle / Transportation": "5050",
    "Internet & Communications": "5060",
    "Home Office / Utilities": "5070",
    "Professional Services": "5080",
    "Insurance": "5090",
    "Banking & Payment Fees": "5100",
    "Office / Administrative": "5110",
    "Other / Needs Review": "5120",
}


def expense_chart_specs():
    """Expense ledger accounts mirroring the approved expense buckets."""
    specs = []
    for name in ExpenseCategory.STARTER_NAMES:
        specs.append({
            "code": _EXPENSE_CODES[name],
            "label": name,
            "category": LEDGER_CATEGORY_EXPENSE,
            "role": LEDGER_ROLE_EXPENSE,
        })
    return specs


def full_chart_specs():
    return STARTER_CHART + expense_chart_specs()


def _role_for_account(fa):
    if fa.account_type == ACCOUNT_TYPE_CREDIT_CARD:
        return LEDGER_CATEGORY_LIABILITY, LEDGER_ROLE_LIABILITY_CARD
    return LEDGER_CATEGORY_ASSET, LEDGER_ROLE_ASSET_CASH


def ensure_chart():
    """Idempotently create the fixed chart roles and link business-owned real
    accounts to their own ledger accounts. Returns the codes created this run.

    Existing accounts are never relabeled, reparented, reactivated or retyped,
    so repeated runs preserve owner configuration and stable IDs. Personal
    accounts are skipped: they keep their register reference but get no business
    ledger balance account.
    """
    created = []
    for spec in full_chart_specs():
        account, was_created = LedgerAccount.objects.get_or_create(
            code=spec["code"],
            defaults={
                "label": spec["label"],
                "category": spec["category"],
                "role": spec["role"],
                "currency": CURRENCY_USD,
                "posting_allowed": spec.get("posting_allowed", True),
            },
        )
        if was_created:
            created.append(account.code)

    for fa in FinancialAccount.objects.filter(ownership=OWNERSHIP_BUSINESS):
        category, role = _role_for_account(fa)
        code = f"FA-{fa.pk}"
        account, was_created = LedgerAccount.objects.get_or_create(
            code=code,
            defaults={
                "label": fa.name,
                "category": category,
                "role": role,
                "currency": fa.currency,
                "posting_allowed": True,
                "source_account": fa,
            },
        )
        if was_created:
            created.append(code)
        elif account.source_account_id is None:
            # Link an already-existing chart account to the real account without
            # touching its owner-edited label, parent or active state.
            account.source_account = fa
            account.save()
    return created
