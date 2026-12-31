"""Synthetic browser-to-ledger mileage checks."""
from datetime import date
from decimal import Decimal

from django.urls import reverse

from . import payments
from .finalize import finalize_invoice
from .invoices import add_allocation, create_draft
from .mileage import allocate_trips_to_draft, create_trip
from .models import JournalLine, JournalEntry, MileageRate
from .tests_m2_005 import _make_base, _make_confirmed_week
from .tests_m4_003_c1b import RouteFixture


class MileageIncomeTests(RouteFixture):
    def setUp(self):
        super().setUp()
        _, self.acme, _, eng, _ = _make_base()
        MileageRate.objects.create(engagement=eng, effective=date(2026, 1, 1), schedule="irs")
        draft = create_draft(self.acme)
        add_allocation(draft, _make_confirmed_week(eng, date(2026, 7, 6), Decimal("1")))
        trip = create_trip(self.acme, date(2026, 7, 6), "A", "B", "10.00", eng)
        allocate_trips_to_draft(draft, [trip], bill={trip.pk: "0.760"})
        self.inv = finalize_invoice(draft, date(2027, 1, 31))
        self.assertEqual(self.inv.frozen_total_cents, 10760)
        self.assertFalse(JournalEntry.objects.exists())

    def review(self, key, service, mileage, bank=None):
        payment = self._receipt(service + mileage, request_id=key, destination=bank,
                                received_on=date(2026, 12, 30))
        response = self.client.get(reverse("receipt_review", args=[payment.pk]), {"suggest": self.inv.pk})
        self.assertContains(response, "Use split for")
        self.assertEqual(response.context["form"].initial["mileage"], "3.80")
        data = self._data(service=str(Decimal(service)/100), reason="Client confirmed the invoice split")
        data["mileage"] = str(Decimal(mileage)/100)
        html, token = self._preview(payment, data)
        self.assertIn("4110", html)
        self.assertEqual(self._confirm(payment, data, token).status_code, 302)
        self._confirm(payment, data, token)
        return payment

    def apply(self, payment, key, service, mileage):
        pk = self.inv.pk
        data = {"effective_date": "2026-12-30", f"apply_{pk}": "53.80",
                f"source_invoice_{pk}": "receipt_direct",
                f"service_invoice_{pk}": service, f"reimb_invoice_{pk}": "0",
                f"mileage_invoice_{pk}": mileage, "request_id": key}
        return self.client.post(reverse("payment_apply", args=[payment.pk]), data)

    def test_partial_full_replay_and_reversal(self):
        first = self.review("first", 5000, 380)
        self.assertContains(self.client.get(reverse("payment_apply", args=[first.pk])),
                            f'name="mileage_invoice_{self.inv.pk}"')
        self.apply(first, "wrong", "49.99", "3.81")
        self.assertFalse(first.applications.exists())
        self.assertEqual(self.apply(first, "first-apply", "50", "3.80").status_code, 302)
        self.apply(first, "first-apply", "50", "3.80")
        self.assertEqual(first.applications.get().mileage_cents, 380)
        self.assertEqual(payments.invoice_balance_cents(self.inv), 5380)
        second = self.review("second", 5000, 380, self.personal_bank)
        self.apply(second, "second-apply", "50", "3.80")
        self.assertEqual(payments.invoice_balance_cents(self.inv), 0)
        self.assertEqual(JournalEntry.objects.count(), 2)
        self.assertEqual(JournalLine.objects.filter(account__code="4110", direction="credit",
                                                    amount_cents=380).count(), 2)
        self.assertTrue(JournalLine.objects.filter(account__code="3200", direction="debit",
                                                   amount_cents=5380).exists())
        payments.reverse_payment(second, "Duplicate payment evidence")
        payments.reverse_payment(second, "Duplicate payment evidence")
        self.assertEqual(payments.invoice_balance_cents(self.inv), 5380)
        self.assertEqual(JournalLine.objects.filter(account__code="4110", direction="debit",
                                                    amount_cents=380).count(), 1)

    def test_override_and_overallocation(self):
        payment = self.review("override", 4800, 580)
        self.apply(payment, "override-apply", "48", "5.80")
        self.assertEqual(payments.remaining_invoice_parts(self.inv)["mileage_cents"], 180)
        self.assertEqual(payments.suggest_invoice_split(self.inv, 2690)["mileage_cents"], 90)
