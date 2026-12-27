"""Isolated synthetic M3 demo seed (owner walkthrough only).

Creates ONLY synthetic records so the owner can click every M3 queue without any
real books, PDFs, bank CSVs, account details or receipts. Run against a protected
demo database (for example set DJANGO_DATA_DIR or DJANGO_TEST_DB to a scratch
location first). Refuses to seed twice unless --force is given. No ledger posting,
no cash-basis revenue, no CSV match, no renumbering. Money is integer cents.
"""

import datetime

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from core import payments
from core.corrections import record_retraction
from core.finalize import finalize_invoice, mark_submitted
from core.invoices import add_allocation, create_draft
from core.models import (
    Business,
    Client,
    CorrectionCredit,
    EffectiveRate,
    Engagement,
    FUNDING_KIND_DIRECT,
    FinancialAccount,
    LegacyInvoice,
    Service,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)

DEMO_CLIENT = "Demo Client Co"
DEMO_ACCOUNT = "Demo Business Checking"


class Command(BaseCommand):
    help = "Seed synthetic M3 receivables/payments/legacy demo data for owner review."

    def add_arguments(self, parser):
        parser.add_argument("--force", action="store_true", help="Seed even if demo data already exists.")

    @transaction.atomic
    def handle(self, *args, **options):
        if hasattr(settings, "BOOKS_PAIRING_HASH"):
            raise CommandError("Native installations only accept lab data at initial installation.")
        if FinancialAccount.objects.filter(name=DEMO_ACCOUNT).exists() and not options["force"]:
            self.stdout.write(self.style.WARNING(
                "Demo data already present. Re-run with --force to add another synthetic set."
            ))
            return

        Business.objects.get_or_create(name="Demo Sole Prop")
        account = FinancialAccount.objects.create(name=DEMO_ACCOUNT, account_type="bank", ownership="business")
        client = Client.objects.create(name=DEMO_CLIENT)
        service = Service.objects.create(name="Demo IT Support")
        engagement = Engagement.objects.create(
            client=client, service=service, description="Demo Retainer", expected_weekly_hours=40,
        )
        EffectiveRate.objects.create(
            engagement=engagement, effective_from=datetime.date(2025, 1, 1), hourly_cents=10000
        )
        EffectiveRate.objects.create(
            engagement=engagement, effective_from=datetime.date(2026, 1, 1), hourly_cents=10000
        )

        def week(start, hours=40):
            return WorkWeek.objects.create(
                engagement=engagement, service_start_date=start,
                service_end_date=start + datetime.timedelta(days=4),
                baseline_hours=hours, status=WORK_WEEK_CONFIRMED,
                confirmed_at=timezone.now(),
            )

        def invoice(start, due):
            draft = create_draft(client)
            add_allocation(draft, week(start))
            return finalize_invoice(draft, due)

        def small_invoice(start, due, hours, submit=False):
            draft = create_draft(client)
            add_allocation(draft, week(start, hours=hours))
            inv = finalize_invoice(draft, due)
            if submit:
                mark_submitted(inv, f"DEMO-SMALL-{start.isoformat()}")
            return inv

        def received(amount_cents, request_id, on):
            payment = payments.record_payment(client, amount_cents, request_id=request_id)
            return payments.confirm_payment(payment, on, account, actor="demo")

        # 1. Submitted, partially paid, past due (open + aging + partial payment).
        submitted = invoice(datetime.date(2026, 3, 2), datetime.date(2026, 3, 17))
        mark_submitted(submitted, "DEMO-BILL-1")
        payment = received(150000, "demo-req-1", datetime.date(2026, 3, 20))
        payments.apply_payment(
            payment, [{"invoice": submitted, "amount_cents": 150000, "effective_date": datetime.date(2026, 3, 20)}],
            actor="demo",
        )

        # 2. Submitted and fully paid (derived Paid).
        paid = invoice(datetime.date(2026, 2, 2), datetime.date(2026, 2, 17))
        mark_submitted(paid, "DEMO-BILL-2")
        paid_payment = received(400000, "demo-req-2", datetime.date(2026, 2, 20))
        payments.apply_payment(
            paid_payment, [{"invoice": paid, "amount_cents": 400000, "effective_date": datetime.date(2026, 2, 20)}],
            actor="demo",
        )

        # 3. Finalized but not submitted, past due (awaiting submission queue).
        invoice(datetime.date(2026, 1, 5), datetime.date(2026, 1, 20))

        # 4. Retracted historical invoice (not counted in active balances).
        historical = invoice(datetime.date(2025, 12, 1), datetime.date(2025, 12, 16))
        mark_submitted(historical, "DEMO-BILL-3")
        record_retraction(historical, timezone.now(), "DEMO retraction")

        # 5. Pending payment awaiting receipt confirmation (uncertain evidence).
        payments.record_payment(client, 90000, request_id="demo-req-3", notice_date=datetime.date(2026, 4, 1))

        # 6. Reviewed legacy archive with a known open balance and one new application.
        legacy = LegacyInvoice.objects.create(
            client=client, original_id="LEG-201", number="",
            issue_date=datetime.date(2025, 9, 1), due_date=datetime.date(2025, 9, 16),
            original_total_cents=90000, known_balance_cents=50000,
            externally_settled=False, payment_history_unknown=True,
            evidence_source="Demo prior billing archive", evidence_label="pdf_only",
            reviewed_at=timezone.now(), reviewer="demo",
        )
        legacy_payment = received(20000, "demo-req-4", datetime.date(2026, 4, 1))
        payments.apply_payment(
            legacy_payment, [{"invoice": legacy, "amount_cents": 20000, "effective_date": datetime.date(2026, 4, 1)}],
            actor="demo",
        )

        # 7. Externally settled legacy archive (reconstruction queue, not derived Paid).
        LegacyInvoice.objects.create(
            client=client, original_id="OLD-118", number="2025-118",
            issue_date=datetime.date(2025, 11, 3), due_date=datetime.date(2025, 11, 18),
            original_total_cents=250000, known_balance_cents=0,
            externally_settled=True, payment_history_unknown=True,
            evidence_source="Demo prior billing archive", evidence_label="pdf_only",
            reviewed_at=timezone.now(), reviewer="demo",
        )

        # 8. Unbilled confirmed week (M2 queue link).
        week(datetime.date(2026, 5, 4))

        # 9. Mixed funding sources with exact source balances (M3-003 / M3-004
        # funding-source selector). A $100.00 receipt funded a $40.00 ordinary
        # application and carries a $60.00 correction credit (standing in for a
        # prior funded-correction excess), leaving $0.00 ordinary headroom. A
        # separate unsent $100.00 invoice is left UNFUNDED so the owner performs
        # the credit application themselves in the guided flow (human suite 3a).
        credit_source_invoice = small_invoice(datetime.date(2026, 6, 1), datetime.date(2026, 6, 16), 1, submit=True)
        mixed_receipt = received(10000, "demo-req-5", datetime.date(2026, 6, 20))
        payments.apply_payment(
            mixed_receipt,
            [{"invoice": credit_source_invoice, "amount_cents": 4000, "effective_date": datetime.date(2026, 6, 20), "funding_kind": FUNDING_KIND_DIRECT}],
            actor="demo",
        )
        mixed_credit = CorrectionCredit.objects.create(
            payment=mixed_receipt, amount_cents=6000, remaining_cents=6000,
        )
        credit_target_invoice = small_invoice(datetime.date(2026, 6, 8), datetime.date(2026, 6, 23), 1)

        # 10. A funded, unsent invoice the owner can correct under the same number
        # (M3-004). Fully paid at $400.00; reducing it to $300.00 in the guided
        # flow keeps the same number current, retains the original PDF version,
        # and leaves the $100.00 excess as a correction credit.
        correctable_invoice = small_invoice(datetime.date(2026, 7, 6), datetime.date(2026, 7, 21), 4)
        correctable_payment = received(40000, "demo-req-6", datetime.date(2026, 7, 25))
        payments.apply_payment(
            correctable_payment,
            [{"invoice": correctable_invoice, "amount_cents": 40000, "effective_date": datetime.date(2026, 7, 25), "funding_kind": FUNDING_KIND_DIRECT}],
            actor="demo",
        )

        self.stdout.write(self.style.SUCCESS(
            "Seeded synthetic M3 demo: submitted partial, paid, awaiting-submission, "
            "retracted historical, pending payment, legacy open (with new application), "
            "legacy externally settled, one unbilled week, a mixed-source receipt with "
            "an exact $60.00 correction credit and an unfunded $100.00 credit target "
            "(ready for a guided credit application), and a fully-paid $400.00 invoice "
            "ready for a same-number funded correction."
        ))
