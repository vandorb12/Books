from django.db import migrations


def seed_chart(apps, schema_editor):
    # Structure/reference roles only: creates stable chart accounts and links
    # business-owned real accounts. Never creates opening balances or postings.
    # Uses historical models via the apps registry so this is safe for clean
    # install, migration replay, and existing DB — no live model imports.
    LedgerAccount = apps.get_model("core", "LedgerAccount")
    FinancialAccount = apps.get_model("core", "FinancialAccount")
    ExpenseCategory = apps.get_model("core", "ExpenseCategory")

    # Fixed chart roles with stable codes. Opening Equity kept separate from
    # income, expense and routine owner funding. Operational A/R is present as a
    # reference account but is not posting-eligible.
    starter_chart = [
        {"code": "1200", "label": "Accounts Receivable (operational view)",
         "category": "asset", "role": "asset_receivable_view",
         "posting_allowed": False},
        {"code": "2100", "label": "Client Credits",
         "category": "liability", "role": "liability_client_credit"},
        {"code": "3000", "label": "Opening Equity",
         "category": "equity", "role": "equity_opening"},
        {"code": "3100", "label": "Owner Contributions",
         "category": "equity", "role": "equity_contribution"},
        {"code": "3200", "label": "Owner Draws",
         "category": "equity", "role": "equity_draw"},
        {"code": "4000", "label": "Service Revenue",
         "category": "income", "role": "income_service"},
        {"code": "4100", "label": "Client Reimbursements",
         "category": "income", "role": "income_reimbursement"},
        {"code": "4200", "label": "Interest Income",
         "category": "income", "role": "income_interest"},
    ]

    for spec in starter_chart:
        LedgerAccount.objects.get_or_create(
            code=spec["code"],
            defaults={
                "label": spec["label"],
                "category": spec["category"],
                "role": spec["role"],
                "currency": "USD",
                "posting_allowed": spec.get("posting_allowed", True),
            },
        )

    # Expense ledger accounts mirroring the approved expense buckets.
    # Using hardcoded names to avoid historical model attribute issues;
    # matches ExpenseCategory.STARTER_NAMES from core.models.
    expense_category_names = [
        "Supplies & Small Equipment",
        "Software & Online Services",
        "Professional Certifications & Dues",
        "Education & Training",
        "Travel",
        "Vehicle / Transportation",
        "Internet & Communications",
        "Home Office / Utilities",
        "Professional Services",
        "Insurance",
        "Banking & Payment Fees",
        "Office / Administrative",
        "Other / Needs Review",
    ]
    expense_code_map = {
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
    for name in expense_category_names:
        code = expense_code_map.get(name)
        if code:
            LedgerAccount.objects.get_or_create(
                code=code,
                defaults={
                    "label": name,
                    "category": "expense",
                    "role": "expense",
                },
            )

    # Link each business-owned real account to its own ledger account.
    for fa in FinancialAccount.objects.filter(ownership="business"):
        if fa.account_type == "credit_card":
            category, role = "liability", "liability_card"
        else:
            category, role = "asset", "asset_cash"
        code = f"FA-{fa.pk}"
        LedgerAccount.objects.get_or_create(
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


def unseed_chart(apps, schema_editor):
    # Seeding is repeatable and never overwrites owner-edited chart accounts; a
    # reverse run must not delete owner-edited chart accounts. Table removal is
    # handled by the structure migration's reverse.
    return


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0032_journalentry_ledgeraccount_journalline"),
    ]

    operations = [
        migrations.RunPython(seed_chart, unseed_chart),
        # Hard boundary for posted journal records: no edit or delete through
        # any path (forms, admin, bulk services, cascading source deletion, or
        # QuerySet.update()/delete()). Corrections are new linked entries.
        migrations.RunSQL(
            sql=(
                "CREATE TRIGGER ledger_journal_entry_no_update BEFORE UPDATE ON ledger_journal_entry "
                "BEGIN SELECT RAISE(ABORT, 'Posted journal entries cannot be edited'); END;"
            ),
            reverse_sql="DROP TRIGGER IF EXISTS ledger_journal_entry_no_update;",
        ),
        migrations.RunSQL(
            sql=(
                "CREATE TRIGGER ledger_journal_entry_no_delete BEFORE DELETE ON ledger_journal_entry "
                "BEGIN SELECT RAISE(ABORT, 'Posted journal entries cannot be deleted'); END;"
            ),
            reverse_sql="DROP TRIGGER IF EXISTS ledger_journal_entry_no_delete;",
        ),
        migrations.RunSQL(
            sql=(
                "CREATE TRIGGER ledger_journal_line_no_update BEFORE UPDATE ON ledger_journal_line "
                "BEGIN SELECT RAISE(ABORT, 'Posted journal lines cannot be edited'); END;"
            ),
            reverse_sql="DROP TRIGGER IF EXISTS ledger_journal_line_no_update;",
        ),
        migrations.RunSQL(
            sql=(
                "CREATE TRIGGER ledger_journal_line_no_delete BEFORE DELETE ON ledger_journal_line "
                "BEGIN SELECT RAISE(ABORT, 'Posted journal lines cannot be deleted'); END;"
            ),
            reverse_sql="DROP TRIGGER IF EXISTS ledger_journal_line_no_delete;",
        ),
    ]