"""M4-004 acceptance tests: corrections and period impact.

Controlling document: M4_004_TICKET.md acceptance 1-6, against
M0_ACCOUNTING_CONTRACT.md Corrections and closed-period examples. Each command's
path is documented in core/ledger_corrections.py: reverse_and_replace for a wrong
posted entry, linked_adjustment for a paid-invoice amount reduction. Net effects
are asserted per account, not just total balance.
"""
from datetime import date

from django.test import TestCase

from core import ledger, ledger_corrections as corr, ledger_mapping as lm, posting
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    CLIENT_PAYMENT_RECEIVED,
    CURRENCY_USD,
    Client,
    ClientPayment,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    PeriodImpact,
    POSTING_STATUS_POSTED,
    PostingRecord,
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    Refund,
    StatementReconciliation,
)

EXPENSE = "5000"
DRAW = "3200"
CREDITS = "2100"
REVENUE = "4000"


def _fa(name):
    return FinancialAccount.objects.create(
        name=name, account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS
    )


class LedgerCorrectionTest(TestCase):
    def setUp(self):
        self.client = Client.objects.create(name="Acme")
        self.bank = _fa("Business Checking")
        ledger.ensure_chart()
        self.bank_code = LedgerAccount.objects.get(source_account=self.bank).code

    def _net(self, code):
        debit = sum(
            l.amount_cents for l in JournalLine.objects.filter(account__code=code, direction="debit")
        )
        credit = sum(
            l.amount_cents for l in JournalLine.objects.filter(account__code=code, direction="credit")
        )
        return debit - credit

    def _post_original_expense(self, event_key, economic_date=date(2026, 3, 1)):
        return posting.post_event(
            event_key=event_key,
            revision=1,
            currency=CURRENCY_USD,
            economic_date=economic_date,
            actor="owner",
            reason="business purchase",
            lines=[
                {"account_id": LedgerAccount.objects.get(code=EXPENSE).pk, "direction": "debit", "amount_cents": 10000},
                {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "credit", "amount_cents": 10000},
            ],
        )

    # Acceptance 1 -----------------------------------------------------------
    def test_wrong_expense_corrected_to_expense_plus_draw(self):
        original = self._post_original_expense("evt-exp-1")
        result = corr.reverse_and_replace(
            "evt-exp-1",
            target_revision=1,
            replacement_lines=[
                {"account_id": LedgerAccount.objects.get(code=EXPENSE).pk, "direction": "debit", "amount_cents": 6000},
                {"account_id": LedgerAccount.objects.get(code=DRAW).pk, "direction": "debit", "amount_cents": 4000},
                {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "credit", "amount_cents": 10000},
            ],
            actor="owner",
            reason="misclassified $40 as owner draw",
            economic_date=date(2026, 3, 2),
        )
        self.assertTrue(result.created)
        # One $100 account movement and net $60 expense remain.
        self.assertEqual(self._net(self.bank_code), -10000)
        self.assertEqual(self._net(EXPENSE), 6000)
        self.assertEqual(self._net(DRAW), 4000)
        # Original, reversal and replacement all present and counted once.
        self.assertEqual(JournalEntry.objects.count(), 3)
        self.assertTrue(
            JournalLine.objects.filter(entry_id=original.entry_id, account__code=EXPENSE, direction="debit", amount_cents=10000).exists()
        )

    # Acceptance 2 -----------------------------------------------------------
    def test_paid_invoice_reduced_then_actual_refund(self):
        payment = ClientPayment.objects.create(
            client=self.client, request_id="req-400", amount_cents=40000,
            status=CLIENT_PAYMENT_RECEIVED, received_on=date(2026, 3, 1),
            destination_account=self.bank, recorded_by="owner",
        )
        receipt = lm.post_receipt(
            payment=payment, service_cents=40000,
            actor="owner", reason="payment on $400 invoice",
        )
        # Paid-invoice reduction: linked adjustment, original receipt NOT reversed.
        evt_key = f"evt-receipt-{payment.pk}"
        corr.linked_adjustment(
            evt_key,
            target_revision=1,
            adjustment_lines=[
                {"account_id": LedgerAccount.objects.get(code=REVENUE).pk, "direction": "debit", "amount_cents": 10000},
                {"account_id": LedgerAccount.objects.get(code=CREDITS).pk, "direction": "credit", "amount_cents": 10000},
            ],
            actor="owner",
            reason="invoice corrected down to $300",
            economic_date=date(2026, 3, 2),
        )
        self.assertEqual(JournalEntry.objects.filter(reverses_id=receipt.entry_id).count(), 0)
        self.assertEqual(self._net(REVENUE), -30000)  # net credit = $300 revenue
        self.assertEqual(self._net(CREDITS), -10000)  # credit liability balance $100
        self.assertEqual(self._net(self.bank_code), 40000)

        # Actual later business-bank refund: separate linked event.
        refund = Refund.objects.create(
            client=self.client, payment=payment, request_id="req-refund", amount_cents=10000,
            source_account=self.bank, disbursed_on=date(2026, 3, 3), confirmed_by="owner",
        )
        lm.post_credit_refund(
            event_key="evt-refund-1", refund=refund, actor="owner", reason="refund excess",
        )
        self.assertEqual(self._net(self.bank_code), 30000)  # cash $300
        self.assertEqual(self._net(CREDITS), 0)  # credit $0

    # Acceptance 3 -----------------------------------------------------------
    def test_repeat_correction_and_refund_are_idempotent(self):
        self._post_original_expense("evt-exp-1")
        replacement_lines = [
            {"account_id": LedgerAccount.objects.get(code=EXPENSE).pk, "direction": "debit", "amount_cents": 6000},
            {"account_id": LedgerAccount.objects.get(code=DRAW).pk, "direction": "debit", "amount_cents": 4000},
            {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "credit", "amount_cents": 10000},
        ]
        first = corr.reverse_and_replace(
            "evt-exp-1", target_revision=1, replacement_lines=replacement_lines,
            actor="owner", reason="misclassified", economic_date=date(2026, 3, 2),
        )
        repeat = corr.reverse_and_replace(
            "evt-exp-1", target_revision=1, replacement_lines=replacement_lines,
            actor="owner", reason="misclassified", economic_date=date(2026, 3, 2),
        )
        self.assertFalse(repeat.created)
        self.assertEqual(repeat.replacement_entry_id, first.replacement_entry_id)
        self.assertEqual(JournalEntry.objects.count(), 3)
        self.assertEqual(PeriodImpact.objects.filter(event_key="evt-exp-1").count(), 1)

    # Acceptance 4 -----------------------------------------------------------
    def test_failure_midway_leaves_no_partial_journal(self):
        self._post_original_expense("evt-exp-1")

        def boom(entry):
            raise ValueError("operational application step failed")

        with self.assertRaises(ValueError):
            corr.reverse_and_replace(
                "evt-exp-1",
                target_revision=1,
                replacement_lines=[
                    {"account_id": LedgerAccount.objects.get(code=EXPENSE).pk, "direction": "debit", "amount_cents": 6000},
                    {"account_id": LedgerAccount.objects.get(code=DRAW).pk, "direction": "debit", "amount_cents": 4000},
                    {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "credit", "amount_cents": 10000},
                ],
                actor="owner",
                reason="misclassified",
                economic_date=date(2026, 3, 2),
                domain_action=boom,
            )
        # Only the original entry survives; no reversal, replacement or impact.
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(PeriodImpact.objects.count(), 0)

    # Acceptance 5 -----------------------------------------------------------
    def test_second_correction_operates_on_current_revision(self):
        self._post_original_expense("evt-exp-1")
        first = corr.reverse_and_replace(
            "evt-exp-1",
            target_revision=1,
            replacement_lines=[
                {"account_id": LedgerAccount.objects.get(code=EXPENSE).pk, "direction": "debit", "amount_cents": 6000},
                {"account_id": LedgerAccount.objects.get(code=DRAW).pk, "direction": "debit", "amount_cents": 4000},
                {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "credit", "amount_cents": 10000},
            ],
            actor="owner", reason="first correction", economic_date=date(2026, 3, 2),
        )
        self.assertEqual(first.revision, 3)
        # Second correction targets the current (replacement) revision.
        second = corr.reverse_and_replace(
            "evt-exp-1",
            target_revision=first.revision,
            replacement_lines=[
                {"account_id": LedgerAccount.objects.get(code=EXPENSE).pk, "direction": "debit", "amount_cents": 5000},
                {"account_id": LedgerAccount.objects.get(code=DRAW).pk, "direction": "debit", "amount_cents": 5000},
                {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "credit", "amount_cents": 10000},
            ],
            actor="owner", reason="second correction", economic_date=date(2026, 3, 3),
        )
        self.assertTrue(second.created)
        self.assertEqual(second.revision, 5)
        self.assertEqual(self._net(EXPENSE), 5000)
        self.assertEqual(self._net(DRAW), 5000)
        self.assertEqual(self._net(self.bank_code), -10000)
        # Complete chain readable: five entries, each superseded revision reversed.
        self.assertEqual(JournalEntry.objects.count(), 5)
        for superseded in (1, 3):
            record = PostingRecord.objects.get(event_key="evt-exp-1", revision=superseded)
            self.assertTrue(JournalEntry.objects.filter(reverses_id=record.entry_id).exists())

    # Acceptance 6 -----------------------------------------------------------
    def test_reconciled_range_marked_for_recheck_with_export_identifiable(self):
        reconciliation = StatementReconciliation.objects.create(
            account=self.bank, period_start=date(2026, 1, 1), period_end=date(2026, 12, 31),
            status=RECONCILIATION_RECONCILED, reviewed_by="owner",
            reviewed_at=None, export_metadata={"generated_at": "2026-02-01", "export_id": "exp-77"},
        )
        self._post_original_expense("evt-exp-1")
        corr.reverse_and_replace(
            "evt-exp-1",
            target_revision=1,
            replacement_lines=[
                {"account_id": LedgerAccount.objects.get(code=EXPENSE).pk, "direction": "debit", "amount_cents": 6000},
                {"account_id": LedgerAccount.objects.get(code=DRAW).pk, "direction": "debit", "amount_cents": 4000},
                {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "credit", "amount_cents": 10000},
            ],
            actor="owner", reason="misclassified", economic_date=date(2026, 3, 2),
        )
        reconciliation.refresh_from_db()
        self.assertEqual(reconciliation.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(reconciliation.prior_review["status"], RECONCILIATION_RECONCILED)
        # Historical saved export metadata remains identifiable.
        self.assertEqual(reconciliation.export_metadata["export_id"], "exp-77")

    def test_locked_period_refuses_silent_mutation(self):
        StatementReconciliation.objects.create(
            account=self.bank, period_start=date(2026, 1, 1), period_end=date(2026, 12, 31),
            status=RECONCILIATION_LOCKED, reviewed_by="owner",
        )
        self._post_original_expense("evt-exp-1")
        with self.assertRaises(corr.LedgerCorrectionBlocked):
            corr.reverse_and_replace(
                "evt-exp-1",
                target_revision=1,
                replacement_lines=[
                    {"account_id": LedgerAccount.objects.get(code=EXPENSE).pk, "direction": "debit", "amount_cents": 6000},
                    {"account_id": LedgerAccount.objects.get(code=DRAW).pk, "direction": "debit", "amount_cents": 4000},
                    {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "credit", "amount_cents": 10000},
                ],
                actor="owner", reason="misclassified", economic_date=date(2026, 3, 2),
            )
        # Refused with no residue: only the original entry survives.
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(PeriodImpact.objects.count(), 0)
        reconciliation = StatementReconciliation.objects.get(account=self.bank)
        self.assertEqual(reconciliation.status, RECONCILIATION_LOCKED)
