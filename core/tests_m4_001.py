"""M4-001 acceptance tests: chart-of-accounts and journal structure.

Controlling document: M4_001_TICKET.md acceptance items 1-5. These tests verify
structure/reference roles, seeding idempotency, the personal-vs-business ledger
boundary, the posted-record write boundary (edit/delete/update blocked),
historical readability, no reinterpretation of posted lines, and exact-cents /
portability identifier retention. They deliberately do NOT exercise a posting
service or balance enforcement (that is M4-002).
"""
from datetime import date

from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.db.utils import DatabaseError
from django.test import TestCase

from core import ledger
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    CURRENCY_USD,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    LEDGER_CATEGORY_ASSET,
    LEDGER_CATEGORY_LIABILITY,
    LEDGER_ROLE_ASSET_CASH,
    LEDGER_ROLE_ASSET_RECEIVABLE_VIEW,
    LEDGER_ROLE_EQUITY_OPENING,
    LEDGER_ROLE_INCOME_REIMBURSEMENT,
    LEDGER_ROLE_LIABILITY_CARD,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    JOURNAL_ENTRY_NORMAL,
    AccountReinterpretError,
    PostedRecordImmutable,
)


def make_entry(actor="owner", reason="test posting", **overrides):
    fields = {
        "actor": actor,
        "reason": reason,
        "economic_date": date(2026, 3, 1),
        "entry_type": JOURNAL_ENTRY_NORMAL,
    }
    fields.update(overrides)
    return JournalEntry.objects.create(**fields)


def make_line(entry, account, direction, amount_cents, memo=""):
    line = JournalLine(
        entry=entry,
        account=account,
        direction=direction,
        amount_cents=amount_cents,
        memo=memo,
    )
    # Test setup only: make_entry produces an unsealed (assembling) entry, so
    # attaching lines here is permitted by the assembly boundary. These tests
    # exercise account/delete boundaries, not the seal boundary itself.
    line.save()
    return line


class SeedIdempotencyTest(TestCase):
    """Acceptance 1: repeating seed preserves IDs and owner labels; no duplicates."""

    def test_repeat_seed_preserves_ids_labels_and_no_duplicates(self):
        ledger.ensure_chart()  # migration already seeded; call again explicitly
        opening = LedgerAccount.objects.get(code="3000")
        opening_pk = opening.pk
        opening.label = "Owner Opening Equity"  # owner edit
        opening.save()

        created = ledger.ensure_chart()  # repeat

        self.assertEqual(created, [])
        self.assertEqual(LedgerAccount.objects.filter(code="3000").count(), 1)
        opening.refresh_from_db()
        self.assertEqual(opening.pk, opening_pk)
        self.assertEqual(opening.label, "Owner Opening Equity")

    def test_operational_ar_is_present_but_not_posting_and_opening_equity_separate(self):
        ledger.ensure_chart()
        ar = LedgerAccount.objects.get(code="1200")
        self.assertEqual(ar.role, LEDGER_ROLE_ASSET_RECEIVABLE_VIEW)
        self.assertFalse(ar.posting_allowed)
        opening = LedgerAccount.objects.get(code="3000")
        self.assertEqual(opening.role, LEDGER_ROLE_EQUITY_OPENING)
        # Opening equity is distinct from income/expense/owner funding codes.
        self.assertNotEqual(opening.role, LedgerAccount.objects.get(code="4000").role)
        self.assertNotEqual(opening.role, LedgerAccount.objects.get(code="3100").role)
        self.assertTrue(LedgerAccount.objects.filter(code="5120").exists())


class PersonalVsBusinessLedgerBoundaryTest(TestCase):
    """Acceptance 2: personal setup creates no business ledger balance; each
    business account gets its own linked ledger account."""

    def test_personal_account_gets_no_ledger_account(self):
        personal = FinancialAccount.objects.create(
            name="Personal Checking",
            account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_PERSONAL,
        )
        ledger.ensure_chart()
        self.assertFalse(LedgerAccount.objects.filter(source_account=personal).exists())

    def test_business_accounts_get_linked_ledger_accounts(self):
        business = FinancialAccount.objects.create(
            name="Business Checking",
            account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS,
        )
        card = FinancialAccount.objects.create(
            name="Business Card",
            account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_BUSINESS,
        )
        ledger.ensure_chart()

        cash = LedgerAccount.objects.get(source_account=business)
        self.assertEqual(cash.code, f"FA-{business.pk}")
        self.assertEqual(cash.role, LEDGER_ROLE_ASSET_CASH)
        self.assertEqual(cash.category, LEDGER_CATEGORY_ASSET)

        liability = LedgerAccount.objects.get(source_account=card)
        self.assertEqual(liability.role, LEDGER_ROLE_LIABILITY_CARD)
        self.assertEqual(liability.category, LEDGER_CATEGORY_LIABILITY)

        # Repeating the seed does not duplicate the linked accounts.
        ledger.ensure_chart()
        self.assertEqual(
            LedgerAccount.objects.filter(source_account__isnull=False).count(), 2
        )


class SourceDeletionBlockedTest(TestCase):
    """Acceptance 3: source deletion cannot erase posted history."""

    def setUp(self):
        self.account = LedgerAccount.objects.get(code="4000")
        self.entry = make_entry()
        self.line = make_line(self.entry, self.account, JOURNAL_DIRECTION_CREDIT, 5000)

    def test_delete_account_with_posted_lines_is_protected(self):
        with self.assertRaises(ProtectedError):
            self.account.delete()
        self.assertTrue(JournalLine.objects.filter(pk=self.line.pk).exists())

    def test_delete_linked_source_account_is_protected(self):
        business = FinancialAccount.objects.create(
            name="Business Checking",
            account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS,
        )
        ledger.ensure_chart()
        linked = LedgerAccount.objects.get(source_account=business)
        make_line(self.entry, linked, JOURNAL_DIRECTION_DEBIT, 5000)
        with self.assertRaises(ProtectedError):
            business.delete()
        self.assertTrue(LedgerAccount.objects.filter(pk=linked.pk).exists())
        self.assertTrue(JournalLine.objects.filter(entry=self.entry).exists())


class PostedRecordWriteBoundaryTest(TestCase):
    """Acceptance 3: ordinary update/delete paths cannot edit or erase history."""

    def setUp(self):
        self.account = LedgerAccount.objects.get(code="4000")
        self.entry = make_entry(actor="owner", reason="original reason")
        self.line = make_line(self.entry, self.account, JOURNAL_DIRECTION_CREDIT, 7777)

    def test_instance_edit_blocked(self):
        self.entry.reason = "tampered"
        with self.assertRaises(PostedRecordImmutable):
            self.entry.save()
        self.line.amount_cents = 1
        with self.assertRaises(PostedRecordImmutable):
            self.line.save()

    def test_instance_delete_blocked(self):
        with self.assertRaises(PostedRecordImmutable):
            self.line.delete()
        with self.assertRaises(PostedRecordImmutable):
            self.entry.delete()

    def test_bulk_queryset_delete_blocked(self):
        # The bulk path raises via the pre_delete signal before any DELETE SQL.
        # Wrap in a savepoint and catch outside it so the outer transaction stays
        # usable for the follow-up existence check.
        try:
            with transaction.atomic():
                JournalLine.objects.all().delete()
        except PostedRecordImmutable:
            pass
        else:
            self.fail("bulk JournalLine.objects.all().delete() was not blocked")
        self.assertTrue(JournalLine.objects.filter(pk=self.line.pk).exists())

    def test_queryset_update_blocked_by_database_trigger(self):
        # QuerySet.update() bypasses model save()/signals; the DB trigger blocks it.
        with self.assertRaises(DatabaseError):
            JournalEntry.objects.filter(pk=self.entry.pk).update(actor="hacked")


class HistoricalReadabilityTest(TestCase):
    """Acceptance 4: historical entries stay readable after rename/deactivation."""

    def test_history_readable_after_rename_and_deactivate(self):
        account = LedgerAccount.objects.get(code="4000")
        entry = make_entry()
        line = make_line(entry, account, JOURNAL_DIRECTION_CREDIT, 4321)

        account.label = "Renamed Revenue"
        account.is_active = False
        account.save()  # rename/deactivate is allowed; it is not a reinterpretation

        line.refresh_from_db()
        self.assertEqual(line.account.label, "Renamed Revenue")
        self.assertFalse(line.account.is_active)
        self.assertEqual(line.amount_cents, 4321)
        self.assertEqual(entry.lines.count(), 1)


class AccountReinterpretationBlockedTest(TestCase):
    """Disallow type/role changes that would reinterpret posted lines."""

    def setUp(self):
        self.account = LedgerAccount.objects.get(code="4000")
        self.entry = make_entry()
        make_line(self.entry, self.account, JOURNAL_DIRECTION_CREDIT, 100)

    def test_role_change_on_posted_account_blocked(self):
        self.account.role = LEDGER_ROLE_INCOME_REIMBURSEMENT
        with self.assertRaises(AccountReinterpretError):
            self.account.save()

    def test_posting_flag_change_on_posted_account_blocked(self):
        self.account.posting_allowed = False
        with self.assertRaises(AccountReinterpretError):
            self.account.save()

    def test_rename_without_posted_lines_is_allowed(self):
        account = LedgerAccount.objects.get(code="4200")
        self.assertFalse(account.journal_lines.exists())
        account.label = "Interest"
        account.save()
        account.refresh_from_db()
        self.assertEqual(account.label, "Interest")


class ExactCentsAndPortabilityTest(TestCase):
    """Acceptance 5: models retain exact integer cents and portability identifiers."""

    def test_exact_cents_and_identifiers(self):
        income = LedgerAccount.objects.get(code="4000")
        contribution = LedgerAccount.objects.get(code="3100")
        entry = JournalEntry.objects.create(
            actor="owner",
            reason="opening contribution",
            economic_date=date(2026, 3, 1),
            entry_type=JOURNAL_ENTRY_NORMAL,
            event_key="evt-1",
            source_refs=[{"kind": "manual_import", "ref": "row-7"}],
        )
        make_line(entry, contribution, JOURNAL_DIRECTION_DEBIT, 1234567)
        make_line(entry, income, JOURNAL_DIRECTION_CREDIT, 1234567)

        line = entry.lines.order_by("id").first()
        self.assertIsInstance(line.amount_cents, int)
        self.assertEqual(line.amount_cents, 1234567)
        self.assertEqual(line.currency, CURRENCY_USD)

        entry.refresh_from_db()
        self.assertEqual(entry.event_key, "evt-1")
        self.assertEqual(entry.source_refs, [{"kind": "manual_import", "ref": "row-7"}])
        self.assertEqual(entry.actor, "owner")
        self.assertEqual(entry.reason, "opening contribution")
        self.assertEqual(entry.economic_date, date(2026, 3, 1))
        self.assertIsNotNone(entry.recorded_at)
        self.assertIsNotNone(entry.pk)
        # Stable IDs retained on both header and line.
        self.assertTrue(all(isinstance(pk, int) for pk in entry.lines.values_list("id", flat=True)))
