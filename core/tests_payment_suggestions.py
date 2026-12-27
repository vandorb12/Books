"""M10-009 tests: suggest a payment split by earliest due date.

Controlling documents: M10_009_TICKET.md (workflow and acceptance),
DECISIONS.md DEC-PAY-ORDER-001 (LOCKED: option B ordering, tie breaks,
customer directions and manual overrides, nothing applies until explicit
confirmation), M3_002_TICKET.md §Behavior 3/4/6/8 (eligibility, caps, durable
request identity, explicit save), M3_005_TICKET.md §Behavior 1-2 (reviewed
legacy eligibility), M10_M13_EXECUTION.md (009 queue). Money is integer cents.
"""

import datetime
import re
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from . import payment_suggestions as suggestions
from . import payments
from .finalize import finalize_invoice
from .invoices import add_allocation, create_draft
from .models import (
    APPLICATION_REVERSED,
    Business,
    Client,
    ClientPayment,
    CorrectionCredit,
    EffectiveRate,
    Engagement,
    FinancialAccount,
    Invoice,
    InvoiceNumberSequence,
    LegacyInvoice,
    PaymentApplication,
    ReceiptComponentReview,
    Service,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)


def _make_base(name="Acme Corp"):
    Business.objects.get_or_create(name="Test Co")
    client = Client.objects.create(name=name)
    service = Service.objects.get_or_create(name="IT Support")[0]
    engagement = Engagement.objects.create(
        client=client, service=service, description="IT Support Retainer",
        expected_weekly_hours=Decimal("40"),
    )
    # 40 h x $400/h = $16,000.00 per confirmed week.
    EffectiveRate.objects.create(
        engagement=engagement, effective_from=datetime.date(2026, 1, 1), hourly_cents=40000
    )
    account = FinancialAccount.objects.create(
        name="Business Checking", account_type="bank", ownership="business"
    )
    return client, engagement, account


def _owner():
    return User.objects.create_user("owner", "o@example.com", "test-password-12345")


def _issue_week(engagement, start):
    return WorkWeek.objects.create(
        engagement=engagement, service_start_date=start,
        service_end_date=start + datetime.timedelta(days=4),
        baseline_hours=Decimal("40"), status=WORK_WEEK_CONFIRMED,
        confirmed_at=datetime.datetime(2026, 3, 1, 12, 0, tzinfo=datetime.timezone.utc),
    )


def _invoice(client, engagement, *, issue, due, week_start):
    """One finalized $16,000.00 invoice with a chosen issue and due date.

    The number sequence is started at 1000 so the synthetic invoices carry
    2026-1001, 2026-1002, 2026-1003 as in the ticket's acceptance example."""
    year = issue.year
    existing = InvoiceNumberSequence.objects.filter(year=year).first()
    if existing is None or existing.last_number < 1000:
        # Start the synthetic year at 1000 so the invoices carry 2026-1001,
        # 2026-1002, 2026-1003 as in the ticket's acceptance example. A later
        # invoice in the same test simply takes the next number.
        InvoiceNumberSequence.objects.update_or_create(
            year=year, defaults={"last_number": max(1000, _floor(year))}
        )
    week = _issue_week(engagement, week_start)
    draft = create_draft(client)
    add_allocation(draft, week)
    with mock.patch("core.finalize._issue_local_date", return_value=issue):
        invoice = finalize_invoice(draft, due)
    return invoice


def _floor(year):
    from .legacy import known_number_floor

    return known_number_floor(year)


def _received(client, account, cents, request_id, received_on=datetime.date(2026, 4, 10)):
    payment = payments.record_payment(client, cents, request_id=request_id)
    return payments.confirm_payment(payment, received_on, account, actor="owner")


def _legacy(client, *, original_id, number, due, balance_cents, externally_settled=False,
            known_balance=True, reviewed=True):
    return LegacyInvoice.objects.create(
        client=client, original_id=original_id, number=number,
        issue_date=datetime.date(2025, 6, 1), due_date=due,
        original_total_cents=balance_cents,
        known_balance_cents=balance_cents if known_balance else None,
        externally_settled=externally_settled,
        payment_history_unknown=True,
        reviewed_at=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=datetime.timezone.utc) if reviewed else None,
        reviewer="owner" if reviewed else "",
        evidence_label="prior books" if reviewed else "",
        evidence_source="legacy" if reviewed else "",
    )


def _review_components(payment, client, account, *, service_cents=0, reimbursement_cents=0,
                       credit_cents=0, advance_cents=0):
    """A synthetic accepted component review standing on one receipt, so the real
    pool limits in core/payments.py apply. Written directly, as the other accepted
    evidence fixtures in these tests are (tests_m3_review_c1c5.py style). The
    components must total the receipt amount (models.py
    receipt_review_components_equal_amount)."""
    return ReceiptComponentReview.objects.create(
        payment=payment, client=client,
        receipt_amount_cents=payment.amount_cents,
        received_on=payment.received_on, destination_account=account,
        service_cents=service_cents, reimbursement_cents=reimbursement_cents,
        credit_cents=credit_cents, advance_cents=advance_cents,
        source_identity={},
        review_signature="0" * 64, event_key=f"synthetic-m10-009-{payment.pk}",
        reviewed_by="owner", reviewed_on=datetime.date(2026, 4, 11),
        note="synthetic review fixture",
    )


def _amounts(result):
    return {row["identity"]: (row["cents"], row["origin"]) for row in result["rows"]}


def _form_amounts(form):
    """What the rendered amount fields actually carry (suggestions included)."""
    out = {}
    for kind, target in form.targets:
        out[(kind, target.pk)] = form[form.field_keys[(kind, target.pk)]].value()
    return out


class OrderingEngineTest(TestCase):
    """DEC-PAY-ORDER-001: due date, then issue date, then invoice number, then
    stable identity. Missing due dates last and flagged."""

    def setUp(self):
        self.client_obj, self.engagement, self.account = _make_base()
        # 2026-1001 issued first, due later; 2026-1002 due first; 2026-1003 last.
        self.i1001 = _invoice(self.client_obj, self.engagement,
                              issue=datetime.date(2026, 3, 2), due=datetime.date(2026, 4, 1),
                              week_start=datetime.date(2026, 3, 2))
        self.i1002 = _invoice(self.client_obj, self.engagement,
                              issue=datetime.date(2026, 3, 9), due=datetime.date(2026, 3, 25),
                              week_start=datetime.date(2026, 3, 9))
        self.i1003 = _invoice(self.client_obj, self.engagement,
                              issue=datetime.date(2026, 3, 16), due=datetime.date(2026, 4, 15),
                              week_start=datetime.date(2026, 3, 16))
        self.payment = _received(self.client_obj, self.account, 2000000, "req-009-order")

    def test_numbers_match_the_ticket_example(self):
        self.assertEqual([i.number for i in (self.i1001, self.i1002, self.i1003)],
                         ["2026-1001", "2026-1002", "2026-1003"])

    def test_suggests_16000_to_1002_then_4000_to_1001(self):
        result = suggestions.suggest_split(self.payment)
        self.assertEqual(
            _amounts(result),
            {
                f"invoice:{self.i1002.pk}": (1600000, "suggested"),
                f"invoice:{self.i1001.pk}": (400000, "suggested"),
                f"invoice:{self.i1003.pk}": (0, "unapplied"),
            },
        )
        self.assertEqual([row["target"].number for row in result["rows"]],
                         ["2026-1002", "2026-1001", "2026-1003"])
        self.assertEqual(result["proposed_cents"], 2000000)
        self.assertEqual(result["unapplied_cents"], 0)

    def test_excess_is_left_unapplied_not_invented_as_a_credit(self):
        big = _received(self.client_obj, self.account, 6000000, "req-009-excess")
        result = suggestions.suggest_split(big)
        self.assertEqual([row["cents"] for row in result["rows"]], [1600000, 1600000, 1600000])
        self.assertEqual(result["unapplied_cents"], 1200000)

    def test_partial_balance_is_suggested_against_the_remaining_balance(self):
        earlier = _received(self.client_obj, self.account, 1000000, "req-009-partial")
        payments.apply_payment(earlier, [{
            "invoice": self.i1002, "amount_cents": 1000000,
            "effective_date": datetime.date(2026, 4, 10),
        }], actor="owner")
        result = suggestions.suggest_split(self.payment)
        self.assertEqual(
            _amounts(result),
            {
                f"invoice:{self.i1002.pk}": (600000, "suggested"),
                f"invoice:{self.i1001.pk}": (1400000, "suggested"),
                f"invoice:{self.i1003.pk}": (0, "unapplied"),
            },
        )

    def test_ties_break_on_issue_date_then_number_then_identity(self):
        # A shared due date that no other invoice has, so the tie breaks decide.
        early = _invoice(self.client_obj, self.engagement,
                         issue=datetime.date(2026, 3, 20), due=datetime.date(2026, 3, 26),
                         week_start=datetime.date(2026, 3, 20))
        late = _invoice(self.client_obj, self.engagement,
                        issue=datetime.date(2026, 3, 22), due=datetime.date(2026, 3, 26),
                        week_start=datetime.date(2026, 3, 22))
        # The record created second but issued first must come first.
        Invoice.objects.filter(pk=late.pk).update(issue_date=datetime.date(2026, 3, 19))
        order = [row["target"].pk for row in suggestions.ordered_targets(self.payment)]
        self.assertEqual(order, [self.i1002.pk, late.pk, early.pk, self.i1001.pk, self.i1003.pk])
        # Same due date AND same issue date: the lower invoice number wins.
        Invoice.objects.filter(pk=early.pk).update(issue_date=datetime.date(2026, 3, 19))
        Invoice.objects.filter(pk=early.pk).update(number="2026-3002")
        Invoice.objects.filter(pk=late.pk).update(number="2026-3001")
        order = [row["target"].number for row in suggestions.ordered_targets(self.payment)]
        self.assertEqual(order, ["2026-1002", "2026-3001", "2026-3002", "2026-1001", "2026-1003"])

    def test_stable_record_identity_breaks_a_final_tie(self):
        """Due date, issue date and number all equal: the order falls back to the
        record's own identity and stays deterministic."""
        late = _invoice(self.client_obj, self.engagement,
                        issue=datetime.date(2026, 3, 22), due=datetime.date(2026, 3, 26),
                        week_start=datetime.date(2026, 3, 22))
        Invoice.objects.filter(pk=late.pk).update(number="2026-3001")
        legacy = _legacy(self.client_obj, original_id="LEG-301", number="2026-3001",
                         due=datetime.date(2026, 3, 26), balance_cents=10000)
        LegacyInvoice.objects.filter(pk=legacy.pk).update(issue_date=datetime.date(2026, 3, 22))
        tied = [
            row for row in suggestions.ordered_targets(self.payment)
            if row["number"] == "2026-3001"
        ]
        self.assertEqual(len(tied), 2)
        self.assertEqual(
            [(row["target"].pk, row["kind"]) for row in tied],
            sorted((row["target"].pk, row["kind"]) for row in tied),
        )
        # The same book always produces the same order.
        again = [row["identity"] for row in suggestions.ordered_targets(self.payment)]
        self.assertEqual(again, [row["identity"] for row in suggestions.ordered_targets(self.payment)])

    def test_missing_due_dates_come_last_and_are_flagged(self):
        legacy = _legacy(self.client_obj, original_id="LEG-201", number="LEG-201",
                         due=None, balance_cents=50000)
        rows = suggestions.ordered_targets(self.payment)
        self.assertTrue(rows[-1]["missing_due_date"])
        self.assertEqual(rows[-1]["target"].pk, legacy.pk)
        self.assertFalse(any(row["missing_due_date"] for row in rows[:-1]))

    def test_reviewed_legacy_is_eligible_and_restricted_legacy_is_not(self):
        reviewed = _legacy(self.client_obj, original_id="LEG-201", number="LEG-201",
                           due=datetime.date(2026, 3, 20), balance_cents=50000)
        unknown = _legacy(self.client_obj, original_id="LEG-202", number="LEG-202",
                          due=datetime.date(2026, 3, 21), balance_cents=40000, known_balance=False)
        settled = _legacy(self.client_obj, original_id="LEG-203", number="LEG-203",
                          due=datetime.date(2026, 3, 22), balance_cents=30000, externally_settled=True)
        unreviewed = _legacy(self.client_obj, original_id="LEG-204", number="LEG-204",
                             due=datetime.date(2026, 3, 23), balance_cents=20000, reviewed=False)
        identities = {row["identity"] for row in suggestions.ordered_targets(self.payment)}
        self.assertIn(f"legacy:{reviewed.pk}", identities)
        for blocked in (unknown, settled, unreviewed):
            self.assertNotIn(f"legacy:{blocked.pk}", identities)
        # The legacy balance is suggested before the later-dated invoices.
        result = suggestions.suggest_split(self.payment)
        self.assertEqual(_amounts(result)[f"legacy:{reviewed.pk}"], (50000, "suggested"))

    def test_another_customers_invoice_is_never_suggested(self):
        other, other_engagement, _ = _make_base("Other Co")
        other_invoice = _invoice(other, other_engagement,
                                 issue=datetime.date(2026, 3, 2), due=datetime.date(2026, 3, 3),
                                 week_start=datetime.date(2026, 3, 2))
        identities = {row["identity"] for row in suggestions.ordered_targets(self.payment)}
        self.assertNotIn(f"invoice:{other_invoice.pk}", identities)

    def test_freeform_notes_are_never_read_as_a_designation(self):
        noted = payments.record_payment(
            self.client_obj, 2000000, request_id="req-009-note",
            evidence_note="Client says to put all of it on 2026-1003",
        )
        payments.confirm_payment(noted, datetime.date(2026, 4, 10), self.account, actor="owner")
        result = suggestions.suggest_split(noted)
        self.assertEqual(_amounts(result)[f"invoice:{self.i1002.pk}"], (1600000, "suggested"))
        self.assertEqual(_amounts(result)[f"invoice:{self.i1003.pk}"], (0, "unapplied"))

    def test_a_correction_credit_is_never_suggested_as_funding(self):
        # A receipt whose whole unapplied balance is a correction credit has no
        # funds a suggestion may use: the owner must name the credit explicitly
        # (core/payments.py C4). The manual path still works.
        receipt = _received(self.client_obj, self.account, 30000, "req-009-credit-src")
        credit = CorrectionCredit.objects.create(
            payment=receipt, amount_cents=30000, remaining_cents=30000
        )
        limits = suggestions.funding_limits(receipt)
        self.assertEqual(limits["credit_cents"], 30000)
        self.assertEqual(limits["budget_cents"], 0)
        result = suggestions.suggest_split(receipt)
        self.assertTrue(all(row["cents"] == 0 for row in result["rows"]))
        self.assertEqual(result["unapplied_cents"], 30000)
        created = payments.apply_payment(receipt, [{
            "invoice": self.i1003, "amount_cents": 30000,
            "effective_date": datetime.date(2026, 4, 10),
            "source_credit": credit, "funding_kind": "credit",
        }], actor="owner", request_id="req-009-credit-manual")
        self.assertEqual(created[0].correction_credit_id, credit.pk)

    def test_reviewed_pools_limit_a_suggestion_without_being_chosen(self):
        """A receipt with an accepted component review has named pools. A
        suggestion may propose at most one pool's headroom per row and never names
        which pool pays it (M3_002_TICKET behavior 4; core/payments.py C2a)."""
        receipt = _received(self.client_obj, self.account, 2000000, "req-009-pools")
        _review_components(receipt, self.client_obj, self.account,
                           service_cents=1600000, credit_cents=400000)
        limits = suggestions.funding_limits(receipt)
        self.assertEqual(limits["basis"], "reviewed pools")
        self.assertEqual(limits["budget_cents"], 2000000)
        self.assertEqual(limits["single_source_cap_cents"], 1600000)
        result = suggestions.suggest_split(receipt)
        self.assertEqual(_amounts(result)[f"invoice:{self.i1002.pk}"], (1600000, "suggested"))
        self.assertEqual(_amounts(result)[f"invoice:{self.i1001.pk}"], (400000, "suggested"))
        # No row carries a funding source: naming one is the owner's action.
        self.assertFalse(any("source" in row or "funding_kind" in row for row in result["rows"]))

    def test_a_suggestion_never_piles_pools_behind_one_application(self):
        """No single reviewed pool covers a $16,000.00 balance, so no single row is
        suggested above the largest pool's headroom: combining pools is the owner's
        explicit choice, checked by the application service at save."""
        receipt = _received(self.client_obj, self.account, 2000000, "req-009-pool-cap")
        _review_components(receipt, self.client_obj, self.account,
                           service_cents=1000000, credit_cents=400000, advance_cents=600000)
        limits = suggestions.funding_limits(receipt)
        self.assertEqual(limits["budget_cents"], 2000000)
        self.assertEqual(limits["single_source_cap_cents"], 1000000)
        result = suggestions.suggest_split(receipt)
        self.assertEqual(_amounts(result)[f"invoice:{self.i1002.pk}"], (1000000, "suggested"))
        self.assertEqual(_amounts(result)[f"invoice:{self.i1001.pk}"], (600000, "suggested"))
        self.assertEqual(_amounts(result)[f"invoice:{self.i1003.pk}"], (400000, "suggested"))
        self.assertTrue(all(row["cents"] <= 1000000 for row in result["rows"]))


def _token(page):
    """The signed suggestion snapshot the screen carries (M10-009 recheck)."""
    match = re.search(r'name="suggest_snapshot" value="([^"]+)"', page.content.decode("utf-8"))
    return match.group(1) if match else ""


class ApplyScreenTest(TestCase):
    """The Apply to invoices screen: an explicit read-only suggestion, editable
    amounts, and an explicit save that re-checks before it writes."""

    def setUp(self):
        self.client_obj, self.engagement, self.account = _make_base()
        self.i1001 = _invoice(self.client_obj, self.engagement,
                              issue=datetime.date(2026, 3, 2), due=datetime.date(2026, 4, 1),
                              week_start=datetime.date(2026, 3, 2))
        self.i1002 = _invoice(self.client_obj, self.engagement,
                              issue=datetime.date(2026, 3, 9), due=datetime.date(2026, 3, 25),
                              week_start=datetime.date(2026, 3, 9))
        self.i1003 = _invoice(self.client_obj, self.engagement,
                              issue=datetime.date(2026, 3, 16), due=datetime.date(2026, 4, 15),
                              week_start=datetime.date(2026, 3, 16))
        self.payment = _received(self.client_obj, self.account, 2000000, "req-009-screen")
        self.url = reverse("payment_apply", kwargs={"pk": self.payment.pk})
        _owner()
        self.client.login(username="owner", password="test-password-12345")

    def _base(self, request_id):
        return {"effective_date": "2026-04-10", "request_id": request_id}

    def _applications(self):
        return {
            app.invoice_id: app.amount_cents
            for app in PaymentApplication.objects.filter(payment=self.payment)
        }

    def test_suggestion_fills_amounts_and_writes_nothing(self):
        with CaptureQueriesContext(connection) as queries:
            page = self.client.post(self.url, {**self._base("req-009-s1"), "suggest": "1"})
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("INSERT", [q["sql"].split()[0].upper() for q in queries])
        self.assertContains(page, "Suggest earliest due first")
        self.assertContains(page, "nothing is applied until you save")
        amounts = _form_amounts(page.context["form"])
        self.assertEqual(
            [amounts[("invoice", pk)] for pk in (self.i1002.pk, self.i1001.pk, self.i1003.pk)],
            ["16000.00", "4000.00", ""],
        )
        # A suggestion never picks a funding source for the owner.
        form = page.context["form"]
        for kind, target in form.targets:
            self.assertFalse(form[form.source_keys[(kind, target.pk)]].value())
        self.assertEqual(PaymentApplication.objects.count(), 0)
        self.assertContains(page, "$20000.00")

    def test_late_customer_direction_recalculates_only_automatic_rows(self):
        data = {**self._base("late-direction"), "suggest": "1"}
        page = self.client.post(self.url, data)
        again = self.client.post(self.url, {
            **data, "suggest_snapshot": _token(page),
            f"apply_{self.i1002.pk}": "16000.00", f"apply_{self.i1001.pk}": "4000.00",
            f"apply_{self.i1003.pk}": "16000.00",
        })
        amounts = _form_amounts(again.context["form"])
        self.assertEqual([amounts[("invoice", invoice.pk)]
                          for invoice in (self.i1001, self.i1002, self.i1003)],
                         ["", "4000.00", "16000.00"])
        self.assertEqual(again.context["suggestion"]["unapplied_cents"], 0)
        self.assertEqual(self._applications(), {})

    def test_customer_direction_then_save_applies_only_that_split(self):
        page = self.client.post(self.url, {
            **self._base("req-009-directed"), "suggest": "1",
            f"apply_{self.i1003.pk}": "16000.00",
        })
        amounts = _form_amounts(page.context["form"])
        self.assertEqual(amounts[("invoice", self.i1003.pk)], "16000.00")
        self.assertEqual(amounts[("invoice", self.i1002.pk)], "4000.00")
        self.assertEqual(amounts[("invoice", self.i1001.pk)], "")
        response = self.client.post(self.url, {
            **self._base("req-009-directed-save"),
            f"apply_{self.i1003.pk}": "16000.00",
            f"apply_{self.i1002.pk}": "4000.00",
            "suggest_snapshot": _token(page),
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._applications(), {self.i1003.pk: 1600000, self.i1002.pk: 400000})
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.consumed_cents, 2000000)
        self.assertEqual(payments.invoice_applied_cents(self.i1001), 0)

    def test_clearing_a_suggestion_leaves_money_unapplied_across_recalculation(self):
        page = self.client.post(self.url, {**self._base("req-009-clear"), "suggest": "1"})
        again = self.client.post(self.url, {
            **self._base("req-009-clear-again"), "suggest": "1",
            f"apply_{self.i1002.pk}": "16000.00", f"apply_{self.i1001.pk}": "",
            f"apply_{self.i1003.pk}": "", "suggest_snapshot": _token(page),
        })
        amounts = _form_amounts(again.context["form"])
        self.assertEqual(amounts[("invoice", self.i1001.pk)], "")
        self.assertEqual(amounts[("invoice", self.i1003.pk)], "")
        self.assertEqual(again.context["suggestion"]["unapplied_cents"], 400000)
        self.assertContains(again, "left unapplied on purpose")
        response = self.client.post(self.url, {
            **self._base("req-009-clear-save"),
            f"apply_{self.i1002.pk}": "16000.00",
            "suggest_snapshot": _token(again),
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._applications(), {self.i1002.pk: 1600000})
        self.payment.refresh_from_db()
        self.assertEqual(payments.available_funds_cents(self.payment), 400000)

    def test_zero_override_survives_recalculation(self):
        page = self.client.post(self.url, {
            **self._base("req-009-zero"), "suggest": "1", f"apply_{self.i1001.pk}": "0.00",
        })
        amounts = _form_amounts(page.context["form"])
        self.assertEqual(amounts[("invoice", self.i1002.pk)], "16000.00")
        self.assertEqual(amounts[("invoice", self.i1001.pk)], "")
        # The zeroed row holds its place: its share is left unapplied, not pushed on.
        self.assertEqual(amounts[("invoice", self.i1003.pk)], "")
        self.assertEqual(page.context["suggestion"]["unapplied_cents"], 400000)
        again = self.client.post(self.url, {
            **self._base("req-009-zero-again"), "suggest": "1",
            f"apply_{self.i1002.pk}": "16000.00", f"apply_{self.i1001.pk}": "",
            f"apply_{self.i1003.pk}": "", "suggest_snapshot": _token(page),
        })
        amounts = _form_amounts(again.context["form"])
        self.assertEqual(amounts[("invoice", self.i1001.pk)], "")
        self.assertEqual(amounts[("invoice", self.i1003.pk)], "")
        self.assertEqual(again.context["suggestion"]["unapplied_cents"], 400000)

    def test_missing_due_date_is_flagged_and_placed_last(self):
        legacy = _legacy(self.client_obj, original_id="LEG-201", number="LEG-201",
                         due=None, balance_cents=50000)
        page = self.client.post(self.url, {**self._base("req-009-missing"), "suggest": "1"})
        self.assertContains(page, "no due date — check")
        order = [(row["kind"], row["label"]) for row in page.context["preview"]]
        self.assertEqual(
            order,
            [("invoice", "2026-1002"), ("invoice", "2026-1001"),
             ("invoice", "2026-1003"), ("legacy", legacy.number)],
        )
        self.assertFalse(any(row["missing_due_date"] for row in page.context["preview"][:-1]))

    def test_leaving_the_screen_applies_nothing(self):
        self.client.post(self.url, {**self._base("req-009-back"), "suggest": "1"})
        detail = self.client.get(reverse("payment_detail", kwargs={"pk": self.payment.pk}))
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(PaymentApplication.objects.count(), 0)
        self.assertEqual(payments.available_funds_cents(self.payment), 2000000)

    def test_stale_balance_stops_the_whole_save_even_though_it_still_fits(self):
        page = self.client.post(self.url, {**self._base("req-009-stale"), "suggest": "1"})
        token = _token(page)
        # Another tab applies $6,000 to 2026-1001 through the ordinary service.
        other = _received(self.client_obj, self.account, 600000, "req-009-other-tab")
        payments.apply_payment(other, [{
            "invoice": self.i1001, "amount_cents": 600000,
            "effective_date": datetime.date(2026, 4, 10),
        }], actor="owner")
        # 2026-1001 still has $10,000 left, so $4,000 would still fit — the
        # reviewed split must still stop for review.
        refused = self.client.post(self.url, {
            **self._base("req-009-stale-save"),
            f"apply_{self.i1002.pk}": "16000.00", f"apply_{self.i1001.pk}": "4000.00",
            "suggest_snapshot": token,
        })
        self.assertEqual(refused.status_code, 200)
        self.assertContains(refused, "The book changed after this split was suggested")
        self.assertContains(refused, "2026-1001 now has $10000.00 remaining")
        self.assertEqual(self._applications(), {})
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.consumed_cents, 0)
        # The refused page now shows the current balances and a fresh token, so
        # an explicit second review is checked against what the owner was shown.
        reviewed = self.client.post(self.url, {
            **self._base("req-009-stale-retry"),
            f"apply_{self.i1002.pk}": "16000.00", f"apply_{self.i1001.pk}": "4000.00",
            "suggest_snapshot": _token(refused),
        })
        self.assertEqual(reviewed.status_code, 302)
        self.assertEqual(self._applications(), {self.i1002.pk: 1600000, self.i1001.pk: 400000})

    def test_a_tampered_token_is_refused(self):
        page = self.client.post(self.url, {**self._base("req-009-tamper"), "suggest": "1"})
        refused = self.client.post(self.url, {
            **self._base("req-009-tamper-save"),
            f"apply_{self.i1002.pk}": "16000.00", f"apply_{self.i1001.pk}": "4000.00",
            "suggest_snapshot": _token(page)[:-4] + "dead",
        })
        self.assertContains(refused, "suggestion token is not valid")
        self.assertEqual(self._applications(), {})

    def test_duplicate_confirmation_applies_once(self):
        page = self.client.post(self.url, {**self._base("req-009-dupe"), "suggest": "1"})
        body = {
            **self._base("req-009-dupe-save"),
            f"apply_{self.i1002.pk}": "16000.00", f"apply_{self.i1001.pk}": "4000.00",
            "suggest_snapshot": _token(page),
        }
        first = self.client.post(self.url, body)
        second = self.client.post(self.url, body)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 302)
        self.assertEqual(PaymentApplication.objects.count(), 2)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.consumed_cents, 2000000)

    def test_manual_allocation_without_a_suggestion_still_works(self):
        response = self.client.post(self.url, {
            **self._base("req-009-manual"),
            f"apply_{self.i1001.pk}": "16000.00", f"apply_{self.i1002.pk}": "4000.00",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._applications(), {self.i1001.pk: 1600000, self.i1002.pk: 400000})

    def test_anonymous_cannot_suggest_or_apply(self):
        self.client.logout()
        suggested = self.client.post(self.url, {**self._base("req-009-anon"), "suggest": "1"})
        saved = self.client.post(self.url, {
            **self._base("req-009-anon-save"), f"apply_{self.i1002.pk}": "16000.00",
        })
        for response in (suggested, saved):
            self.assertEqual(response.status_code, 302)
            self.assertIn(reverse("login"), response.url)
        self.assertEqual(PaymentApplication.objects.count(), 0)

    def test_an_audited_reversal_after_confirmation_preserves_originals(self):
        page = self.client.post(self.url, {**self._base("req-009-reverse"), "suggest": "1"})
        self.client.post(self.url, {
            **self._base("req-009-reverse-save"),
            f"apply_{self.i1002.pk}": "16000.00", f"apply_{self.i1001.pk}": "4000.00",
            "suggest_snapshot": _token(page),
        })
        application = PaymentApplication.objects.get(invoice=self.i1002)
        response = self.client.post(
            reverse("payment_application_reverse", kwargs={"pk": application.pk}),
            {"reason": "Owner meant 2026-1003 instead"},
        )
        self.assertEqual(response.status_code, 302)
        application.refresh_from_db()
        self.assertEqual(application.status, APPLICATION_REVERSED)
        self.assertEqual(PaymentApplication.objects.count(), 2)  # the original is kept
        self.assertEqual(payments.invoice_applied_cents(self.i1002), 0)
        detail = self.client.get(reverse("payment_detail", kwargs={"pk": self.payment.pk}))
        self.assertContains(detail, "Owner meant 2026-1003 instead")


class ReviewedReceiptScreenTest(TestCase):
    """A receipt with an accepted component review names its own pools. The
    suggestion still only fills amounts, and the save is refused until the owner
    names the source of every application (M3_002_TICKET behavior 4)."""

    def setUp(self):
        self.client_obj, self.engagement, self.account = _make_base()
        self.i1002 = _invoice(self.client_obj, self.engagement,
                              issue=datetime.date(2026, 3, 9), due=datetime.date(2026, 3, 25),
                              week_start=datetime.date(2026, 3, 9))
        self.i1001 = _invoice(self.client_obj, self.engagement,
                              issue=datetime.date(2026, 3, 2), due=datetime.date(2026, 4, 1),
                              week_start=datetime.date(2026, 3, 2))
        self.payment = _received(self.client_obj, self.account, 2000000, "req-009-reviewed")
        _review_components(self.payment, self.client_obj, self.account,
                           service_cents=1600000, credit_cents=400000)
        self.url = reverse("payment_apply", kwargs={"pk": self.payment.pk})
        _owner()
        self.client.login(username="owner", password="test-password-12345")

    def test_manual_amount_reserves_its_named_pool_before_suggesting(self):
        page = self.client.post(self.url, {
            "effective_date": "2026-04-10", "request_id": "reserve-service", "suggest": "1",
            f"apply_{self.i1001.pk}": "10000.00",
            f"source_invoice_{self.i1001.pk}": "receipt_direct",
        })
        # $6k of service and $4k of credit remain, with only one invoice left.
        result = page.context["suggestion"]
        self.assertEqual(result["unapplied_cents"], 400000)
        self.assertEqual(_amounts(result)[f"invoice:{self.i1002.pk}"], (600000, "suggested"))
        self.assertFalse(PaymentApplication.objects.exists())

    def test_a_reviewed_suggestion_leaves_the_source_unnamed_and_unsaved(self):
        page = self.client.post(self.url, {
            "effective_date": "2026-04-10", "request_id": "req-009-reviewed-suggest",
            "suggest": "1",
        })
        self.assertEqual(page.status_code, 200)
        amounts = _form_amounts(page.context["form"])
        self.assertEqual(amounts[("invoice", self.i1002.pk)], "16000.00")
        self.assertEqual(amounts[("invoice", self.i1001.pk)], "4000.00")
        form = page.context["form"]
        for kind, target in form.targets:
            self.assertFalse(form[form.source_keys[(kind, target.pk)]].value())
        # Saving what the suggestion filled is refused: a reviewed receipt must
        # state a real funding source per application, never an inferred one.
        refused = self.client.post(self.url, {
            "effective_date": "2026-04-10", "request_id": "req-009-reviewed-save",
            f"apply_{self.i1002.pk}": "16000.00", f"apply_{self.i1001.pk}": "4000.00",
            "suggest_snapshot": _token(page),
        })
        self.assertEqual(refused.status_code, 200)
        self.assertContains(refused, "Choose the actual funding source")
        self.assertEqual(PaymentApplication.objects.count(), 0)
