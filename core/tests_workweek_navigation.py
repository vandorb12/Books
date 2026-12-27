"""Owner workflow: open unbilled work, correct it, and reconfirm safely.

M10-002: every ordinary write POST now carries the write credentials the
detail page rendered for its form (submission id, expected revision and
saved-hours display context), exactly as a browser would return them.
"""
import datetime as dt
import re
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from core.tests_m2_001 import _make_base, _make_owner
from core.models import EffectiveRate, LegacyCoverage, WorkWeek
from core.invoices import create_draft, add_allocation
from core.workweeks import confirm_week, start_correction, WorkWeekServiceError


def _meta_from_html(html, needle):
    """The rendered form's write credentials, read from the page markup."""
    forms = re.findall(r'<form\b[^>]*>(.*?)</form>', html, re.S)
    markup = next(f for f in forms if needle in f)
    return dict(re.findall(
        r'name="(submission_id|expected_revision|saved_hours|form_proof)" value="([^"]+)"',
        markup))


class UnbilledWorkNavigationTest(TestCase):
    def setUp(self):
        _, self.customer, _, self.engagement = _make_base()
        self.client.force_login(_make_owner())
        self.week = WorkWeek.objects.create(
            engagement=self.engagement, service_start_date=dt.date(2026, 9, 14),
            service_end_date=dt.date(2026, 9, 18), baseline_hours=Decimal('40'))
        confirm_week(self.week, actor='owner')

    def meta(self, needle):
        """Fresh credentials for the form on the current detail page whose
        markup contains `needle` — like re-opening the page in the browser."""
        html = self.client.get(
            reverse('workweek_detail', args=[self.week.pk])).content.decode()
        return _meta_from_html(html, needle)

    def test_open_reopen_adjust_reconfirm_preserves_history(self):
        detail_url = reverse('workweek_detail', args=[self.week.pk])
        queue_url = reverse('workweek_unbilled_list')
        self.assertContains(self.client.get(queue_url), f'href="{detail_url}"')
        self.client.get(detail_url)
        self.week.refresh_from_db()
        self.assertEqual(self.week.status, 'confirmed')
        self.assertEqual(self.week.events.count(), 1)
        self.client.post(reverse('workweek_correct', args=[self.week.pk]),
                         {'reason': 'Two hours entered incorrectly',
                          **self.meta('Change confirmed hours')})
        self.assertNotContains(self.client.get(queue_url), f'href="{detail_url}"')
        self.client.post(reverse('workweek_add_adjustment', args=[self.week.pk]), {
            'service_date': '2026-09-14', 'category': 'Other',
            'hours': '-2', 'note': 'Corrected hours',
            **self.meta('id="confirm-hours"')})
        self.client.post(reverse('workweek_confirm', args=[self.week.pk]),
                         self.meta('id="confirm-hours"'))
        self.week.refresh_from_db()
        self.assertEqual(self.week.baseline_hours, Decimal('40'))
        self.assertEqual(self.week.effective_hours, Decimal('38'))
        self.assertEqual(list(self.week.events.order_by('timestamp', 'pk').values_list(
            'action', flat=True)), ['confirm', 'correction_start', 'confirm'])
        self.assertContains(self.client.get(queue_url), f'href="{detail_url}"')

    def test_zero_hour_week_can_be_opened_for_review(self):
        self.week.baseline_hours = Decimal('0')
        self.week.save(update_fields=['baseline_hours'])
        self.assertContains(self.client.get(reverse('workweek_unbilled_list')),
                            f'href="{reverse("workweek_detail", args=[self.week.pk])}"')

    def test_reopening_has_one_action_and_primary_controls_precede_history(self):
        detail_url = reverse('workweek_detail', args=[self.week.pk])
        response = self.client.get(detail_url)
        self.assertNotContains(response, 'type="checkbox"')
        html = response.content.decode()
        self.assertLess(html.index("This week's hours"), html.index('id="change-hours-heading"'))
        self.assertLess(html.index('id="change-hours-heading"'), html.index('<summary>History'))
        self.client.post(reverse('workweek_correct', args=[self.week.pk]),
                         {'reason': 'Fix hours',
                          **self.meta('Change confirmed hours')})
        html = self.client.get(detail_url).content.decode()
        self.assertLess(html.index('1. Check and change hours'), html.index('2. Confirm the hours'))
        self.assertLess(html.index('2. Confirm the hours'), html.index('<summary>Saved adjustments'))

    def test_reopening_without_a_reason_keeps_confirmation_and_explains_error(self):
        response = self.client.post(reverse('workweek_correct', args=[self.week.pk]),
                                    {'reason': ' ',
                                     **self.meta('Change confirmed hours')},
                                    follow=True)
        self.assertContains(response, 'Enter a reason before reopening this week.')
        self.week.refresh_from_db()
        self.assertEqual(self.week.status, 'confirmed')
        self.assertEqual(self.week.events.count(), 1)
        self.assertEqual(self.week.revision, 1)

    def test_typed_adjustment_is_submitted_with_confirmation(self):
        start_correction(self.week, actor='owner', reason='Correct two hours')
        html = self.client.get(reverse('workweek_detail', args=[self.week.pk])).content.decode()
        forms = re.findall(r'<form\b[^>]*action="([^"]+)"[^>]*>(.*?)</form>', html, re.S)
        action, markup = next((url, fields) for url, fields in forms if 'id="confirm-hours"' in fields)
        # Model the browser: only controls belonging to the clicked button's form submit.
        entered = {'service_date': '2026-09-14', 'category': 'Other', 'hours': '-2', 'note': 'Two hours too many'}
        names = set(re.findall(r'\bname="([^"]+)"', markup))
        payload = {name: value for name, value in entered.items() if name in names}
        # The rendered hidden write credentials go back unchanged.
        payload.update(_meta_from_html(html, 'id="confirm-hours"'))
        self.client.post(action, payload)
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal('38'))
        self.assertEqual(self.week.status, 'confirmed')
        self.assertEqual(self.week.adjustments.count(), 1)

    def test_invalid_adjustment_cannot_confirm_and_keeps_entered_values(self):
        start_correction(self.week, actor='owner', reason='Correct two hours')
        response = self.client.post(reverse('workweek_confirm', args=[self.week.pk]), {
            'service_date': '2026-09-14', 'category': '', 'hours': '-2', 'note': 'Keep this note',
            **self.meta('id="confirm-hours"')})
        self.week.refresh_from_db()
        self.assertEqual(self.week.status, 'needs_confirmation')
        self.assertEqual(self.week.adjustments.count(), 0)
        self.assertEqual(self.week.revision, 1)
        self.assertContains(response, 'Keep this note')

    def test_negative_result_rolls_back_adjustment_and_confirmation(self):
        start_correction(self.week, actor='owner', reason='Check invalid correction')
        self.client.post(reverse('workweek_confirm', args=[self.week.pk]), {
            'service_date': '2026-09-14', 'category': 'Other', 'hours': '-41', 'note': 'Too much',
            **self.meta('id="confirm-hours"')})
        self.week.refresh_from_db()
        self.assertEqual(self.week.status, 'needs_confirmation')
        self.assertEqual(self.week.effective_hours, Decimal('40'))
        self.assertEqual(self.week.adjustments.count(), 0)
        self.assertEqual(self.week.revision, 1)

    def reserve_week(self):
        EffectiveRate.objects.create(engagement=self.engagement,
                                    effective_from=dt.date(2026, 9, 1), hourly_cents=10000)
        invoice = create_draft(self.customer)
        add_allocation(invoice, self.week)
        return invoice

    def test_reserved_week_is_not_offered_as_unbilled_and_links_to_invoice(self):
        invoice = self.reserve_week()
        detail_url = reverse('workweek_detail', args=[self.week.pk])
        self.assertNotContains(self.client.get(reverse('workweek_unbilled_list')),
                               f'href="{detail_url}"')
        response = self.client.get(detail_url)
        self.assertContains(response, f'href="{reverse("invoice_draft_detail", args=[invoice.pk])}"')
        self.assertNotContains(response, 'Change confirmed hours')

    def test_reserved_week_cannot_reopen_via_direct_post_or_service(self):
        meta = self.meta('Change confirmed hours')
        self.reserve_week()
        with self.assertRaises(WorkWeekServiceError):
            start_correction(self.week, actor='owner', reason='Must use invoice')
        # A valid form issued before the allocation must also be blocked.
        response = self.client.post(reverse('workweek_correct', args=[self.week.pk]),
                                    {'reason': 'Must use invoice', **meta}, follow=True)
        self.assertContains(response, 'held by an invoice')
        self.assertNotContains(response, 'could not verify this form')
        self.week.refresh_from_db()
        self.assertEqual(self.week.status, 'confirmed')
        self.assertEqual(self.week.events.count(), 1)

    def test_reviewed_legacy_week_cannot_reopen(self):
        LegacyCoverage.objects.create(week=self.week, is_reviewed=True)
        with self.assertRaises(WorkWeekServiceError):
            start_correction(self.week, actor='owner', reason='Covered work')
        self.week.refresh_from_db()
        self.assertEqual(self.week.status, 'confirmed')
        self.assertEqual(self.week.events.count(), 1)
