"""Owner-guided invoice flow: selections, exact splits, safe backtracking."""
import datetime
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Business, Client, Service, Engagement, EffectiveRate, WorkWeek, Invoice
from .invoices import add_allocation, create_draft
from .purchases import create_purchase, allocate_purchases_to_draft


class InvoiceBuilderTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user("builder-owner"))
        Business.objects.create(name="Synthetic business")
        self.customer = Client.objects.create(name="Synthetic customer")
        self.engagement = Engagement.objects.create(client=self.customer,
            service=Service.objects.create(name="Support"), description="IT support")
        self.rate = EffectiveRate.objects.create(engagement=self.engagement,
            effective_from=datetime.date(2026, 1, 1), hourly_cents=10000)
        self.week = self.make_week(2)
        self.draft = create_draft(self.customer)

    def make_week(self, day):
        start = datetime.date(2026, 3, day)
        return WorkWeek.objects.create(engagement=self.engagement,
            service_start_date=start, service_end_date=start + datetime.timedelta(days=4),
            baseline_hours=Decimal("40"), status="confirmed")

    def detail(self, step=None):
        return self.client.get(reverse("invoice_draft_detail", args=[self.draft.pk]),
            {"step": step} if step else {})

    def select(self, data):
        return self.client.post(reverse("invoice_draft_select_weeks", args=[self.draft.pk]), data, follow=True)

    def test_empty_start_and_step_resume(self):
        page = self.detail()
        self.assertContains(page, "What work should we include?")
        self.assertNotContains(page, '<h2>When should they pay?</h2>')
        self.assertNotContains(page, 'checked')
        self.assertContains(page, "$4000.00")
        self.assertEqual(self.draft.allocations.count(), 0)
        self.detail("expenses")
        self.assertEqual(self.detail().context["step"], "expenses")
        self.assertContains(self.detail("client"), "Who are you billing?")

    def test_batch_exact_total_and_duplicate_retry(self):
        other = self.make_week(9)
        page = self.select({"work_week": [self.week.pk, other.pk]})
        self.assertContains(page, "$8000.00")
        self.assertEqual(self.draft.allocations.count(), 2)
        self.select({"work_week": [self.week.pk, other.pk]})
        self.assertEqual(self.draft.allocations.count(), 2)

    def test_batch_failure_rolls_back_every_selection(self):
        other = self.make_week(9)
        other.status = "skipped"
        other.save()
        self.select({"work_week": [self.week.pk, other.pk]})
        self.assertEqual(self.draft.allocations.count(), 0)

    def test_other_client_selection_rolls_back_batch(self):
        other = self.make_week(9)
        customer = Client.objects.create(name="Other customer")
        other.engagement = Engagement.objects.create(client=customer,
            service=self.engagement.service, description="Other work")
        other.save()
        self.select({"work_week": [self.week.pk, other.pk]})
        self.assertFalse(self.draft.allocations.exists())

    def test_boundary_needs_explicit_split_and_keeps_invalid_inputs(self):
        new = EffectiveRate.objects.create(engagement=self.engagement,
            effective_from=datetime.date(2026, 3, 4), hourly_cents=11000)
        old_key = f"week_{self.week.pk}_rate_{self.rate.pk}"
        new_key = f"week_{self.week.pk}_rate_{new.pk}"
        self.assertContains(self.detail(), 'value=""')
        page = self.select({"work_week": self.week.pk, old_key: "24", new_key: "17"})
        self.assertEqual(self.draft.allocations.count(), 0)
        self.assertContains(page, 'value="17"')
        self.assertContains(page, 'checked')
        self.select({"work_week": self.week.pk, old_key: "24", new_key: "16"})
        self.assertEqual(self.draft.total_cents, 416000)

    def test_nonfinite_and_overprecision_split_rejected(self):
        new = EffectiveRate.objects.create(engagement=self.engagement,
            effective_from=datetime.date(2026, 3, 4), hourly_cents=11000)
        for invalid in ("NaN", "Infinity", "24.001", "-1"):
            self.select({"work_week": self.week.pk,
                f"week_{self.week.pk}_rate_{self.rate.pk}": invalid,
                f"week_{self.week.pk}_rate_{new.pk}": "16"})
            self.assertFalse(self.draft.allocations.exists())

    def test_remove_preserves_week_and_releases_it(self):
        allocation = add_allocation(self.draft, self.week)
        self.client.post(reverse("invoice_draft_remove_item", args=[self.draft.pk]),
            {"kind": "work", "item": allocation.pk})
        self.week.refresh_from_db()
        self.assertEqual(self.week.status, "confirmed")
        self.assertEqual(self.week.effective_hours, Decimal("40"))
        self.assertFalse(self.week.allocations.exists())
        self.select({"work_week": self.week.pk})
        self.assertEqual(self.draft.total_cents, 400000)

    def test_remove_purchase_preserves_source_and_total(self):
        purchase = create_purchase(self.customer, datetime.date(2026, 3, 2), "Adapter", 12500)
        allocation = allocate_purchases_to_draft(self.draft, [purchase])[0]
        self.client.post(reverse("invoice_draft_remove_item", args=[self.draft.pk]),
            {"kind": "purchase", "item": allocation.pk})
        purchase.refresh_from_db()
        self.assertEqual(purchase.amount_cents, 12500)
        self.assertEqual(self.draft.total_cents, 0)

    def test_replacement_and_other_invoice_removals_blocked(self):
        allocation = add_allocation(self.draft, self.week)
        self.draft.replacement_for = create_draft(self.customer)
        self.draft.save()
        page = self.client.post(reverse("invoice_draft_remove_item", args=[self.draft.pk]),
            {"kind": "work", "item": allocation.pk}, follow=True)
        self.assertContains(page, "Use Correct selected work or sources")
        self.assertTrue(self.draft.allocations.exists())
        other_draft = create_draft(self.customer)
        response = self.client.post(reverse("invoice_draft_remove_item", args=[other_draft.pk]),
            {"kind": "work", "item": allocation.pk})
        self.assertEqual(response.status_code, 404)

    def test_payment_error_stays_on_payment_then_save_continues(self):
        url = reverse("invoice_draft_set_terms", args=[self.draft.pk])
        data = {"payment_term_override": "net_30", "late_wording_mode": "custom",
                "late_wording_override": "", "continue": "1"}
        self.assertContains(self.client.post(url, data), "What should the note say?")
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.payment_term_override, "")
        data["late_wording_override"] = "Please contact us about late payments."
        response = self.client.post(url, data)
        self.assertRedirects(response, reverse("invoice_finalize_review", args=[self.draft.pk]))
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.payment_term_override, "net_30")

    def test_get_remove_and_anonymous_requests_do_not_mutate(self):
        allocation = add_allocation(self.draft, self.week)
        url = reverse("invoice_draft_remove_item", args=[self.draft.pk])
        self.client.get(url, {"kind": "work", "item": allocation.pk})
        self.client.logout()
        self.assertEqual(self.client.post(url, {"kind": "work", "item": allocation.pk}).status_code, 302)
        self.assertTrue(self.draft.allocations.exists())

    def test_continue_saves_work_or_skips_empty_without_losing_existing_work(self):
        page = self.select({"work_week": self.week.pk, "continue": "1"})
        self.assertEqual(page.context["step"], "expenses")
        self.assertEqual(self.draft.total_cents, 400000)
        self.detail("work")
        page = self.select({"continue": "1"})
        self.assertEqual(page.context["step"], "expenses")
        self.assertEqual(self.draft.total_cents, 400000)

    def test_continue_saves_expenses_and_mileage_atomically(self):
        from .models import MileageTrip
        purchase = create_purchase(self.customer, datetime.date(2026, 3, 2), "Adapter", 12500)
        trip = MileageTrip.objects.create(client=self.customer, trip_date=datetime.date(2026, 3, 2),
            start_location="Home", destination="Office", entered_miles=Decimal("12.50"))
        url = reverse("invoice_draft_select_expenses", args=[self.draft.pk])
        page = self.client.post(url, {"purchase": purchase.pk, "trip": trip.pk, "continue": "1"}, follow=True)
        self.assertEqual(page.context["step"], "payment")
        self.assertEqual(self.draft.total_cents, 12500)
        self.assertEqual(self.draft.mileage_allocations.count(), 1)
        another = create_purchase(self.customer, datetime.date(2026, 3, 2), "Cable", 2500)
        page = self.client.post(url, {"purchase": another.pk, "trip": trip.pk, "continue": "1"}, follow=True)
        self.assertEqual(page.context["step"], "expenses")
        self.assertFalse(another.allocations.exists())
        self.assertEqual(self.draft.total_cents, 12500)

    def test_deadline_prefill_uses_local_issue_date_and_resolved_override(self):
        self.draft.payment_term_override = "net_30"
        self.draft.save()
        with mock.patch("django.utils.timezone.localdate", return_value=datetime.date(2026, 12, 31)):
            page = self.client.get(reverse("invoice_finalize_review", args=[self.draft.pk]))
        self.assertEqual(page.context["deadline_value"], "2027-01-30")
        self.assertContains(page, 'value="2027-01-30"')
        self.assertContains(page, "change this date if your agreement differs")

    def test_custom_deadline_blank_and_existing_replacement_date_preserved(self):
        self.draft.payment_term_override = "custom"
        self.draft.save()
        page = self.client.get(reverse("invoice_finalize_review", args=[self.draft.pk]))
        self.assertEqual(page.context["deadline_value"], "")
        self.draft.due_date = datetime.date(2026, 10, 20)
        self.draft.save()
        page = self.client.get(reverse("invoice_finalize_review", args=[self.draft.pk]))
        self.assertEqual(page.context["deadline_value"], "2026-10-20")

    def test_empty_deadline_post_not_silently_replaced(self):
        page = self.client.post(reverse("invoice_finalize_confirm", args=[self.draft.pk]), {"due_date": ""})
        self.assertEqual(page.context["deadline_value"], "")
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, "draft")

    def test_deadline_presets_calendar_edges(self):
        from .invoices import suggest_payment_deadline
        date = datetime.date(2028, 2, 28)
        for days in (7, 15, 30, 45, 60, 90):
            self.assertEqual(suggest_payment_deadline(f"net_{days}", date), date + datetime.timedelta(days=days))
        self.assertEqual(suggest_payment_deadline("eom", date), datetime.date(2028, 2, 29))
        self.assertEqual(suggest_payment_deadline("eom", datetime.date(2026, 12, 5)), datetime.date(2026, 12, 31))
        self.assertEqual(suggest_payment_deadline("due_on_receipt", date), date)
        self.assertIsNone(suggest_payment_deadline("custom", date))
        self.assertIsNone(suggest_payment_deadline("unresolved", date))
