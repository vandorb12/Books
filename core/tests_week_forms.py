"""M10-002 acceptance tests — every ordinary workweek form is protected.

Browser-level checks of the M10_002_TICKET.md acceptance list (synthetic
data only, isolated storage): two authenticated clients (two tabs) at
40/rev1 — the first saves −2, the stale confirm and the stale −2 are both
refused at 38/rev2 while the saved total stays 38 and pending; the conflict
page compares what each side saw and keeps rejected input escaped and out of
URLs; an exact repeat creates one receipt; a changed retry asks the owner to
review; a fresh reviewed confirmation succeeds; missing or forged metadata
fails safely on every ordinary action; skip/reopen/correction, the invoice
hold, an invalid adjustment and the no-JS POST flow are all covered;
validation errors keep entered values without a revision bump.

Competing changes are made through core.week_changes.execute_week_change —
the only path that advances a revision (the plain domain services never
touch it). No migrations, no owner data, no real database.
"""
import datetime as dt
import uuid
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from core.tests_m2_001 import _make_base, _make_owner
from core.tests_workweek_navigation import _meta_from_html
from core.invoices import create_draft, add_allocation
from core.models import EffectiveRate, WeekChangeReceipt, WorkWeek
from core.week_changes import (
    OP_ADD_ADJUSTMENT, OP_CONFIRM, OP_REOPEN, OP_SKIP, OP_START_CORRECTION,
    execute_week_change,
)
from core.workweeks import confirm_week

MONDAY = dt.date(2026, 9, 14)
TUESDAY = dt.date(2026, 9, 15)
FRIDAY = dt.date(2026, 9, 18)


def _adjustment(hours="-2", service_date=TUESDAY, note="Sick day"):
    return {'service_date': service_date.isoformat(), 'category': 'Sick / Personal',
            'hours': hours, 'note': note}


class WeekFormProtectionTestBase(TestCase):
    """One 40-hour needs_confirmation week at revision 1, one owner."""

    def setUp(self):
        self.business, self.customer, self.service, self.engagement = _make_base()
        self.owner = _make_owner()
        self.client.force_login(self.owner)
        self.week = WorkWeek.objects.create(
            engagement=self.engagement, service_start_date=MONDAY,
            service_end_date=FRIDAY, baseline_hours=Decimal("40"))

    def url(self, name):
        return reverse(name, args=[self.week.pk])

    def meta(self, client=None, needle='id="confirm-hours"'):
        """Fresh rendered credentials, as the browser returns them."""
        client = client or self.client
        html = client.get(self.url('workweek_detail')).content.decode()
        return _meta_from_html(html, needle)

    def service_change(self, operation, expected_revision, payload=None):
        """A competing change through the service (advances the revision)."""
        return execute_week_change(
            week_id=self.week.pk, expected_revision=expected_revision,
            user=self.owner, submission_id=uuid.uuid4(), operation=operation,
            payload=payload, source="service")

    def saved_adjustment(self, expected_revision, hours="-2", note="Saved first"):
        return self.service_change(
            OP_ADD_ADJUSTMENT, expected_revision,
            {'service_date': TUESDAY, 'category': 'Sick / Personal',
             'hours': Decimal(hours), 'note': note})

    def refresh(self):
        self.week.refresh_from_db()
        return self.week

    def event_actions(self):
        return list(self.week.events.order_by('timestamp', 'pk')
                    .values_list('action', flat=True))


class TwoClientStaleWriteTests(WeekFormProtectionTestBase):
    """Two authenticated clients (two tabs) both see 40/rev1. The first
    saves −2; the stale confirm and the stale −2 are both refused, and the
    saved total stays 38 and pending."""

    def setUp(self):
        super().setUp()
        self.other = self.client_class()
        self.other.force_login(self.owner)

    def test_stale_confirm_and_stale_minus_two_both_refused(self):
        first = self.meta()
        stale = self.meta(self.other)  # the second tab rendered at 40/rev1
        self.client.post(self.url('workweek_add_adjustment'),
                         {**_adjustment(), **first})
        week = self.refresh()
        self.assertEqual((week.effective_hours, week.revision),
                         (Decimal("38"), 2))

        # Stale second confirm: refused, nothing written.
        response = self.other.post(self.url('workweek_confirm'), stale)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "changed before your submission",
                            status_code=409)
        # Stale second −2: refused too.
        response = self.other.post(self.url('workweek_add_adjustment'),
                                   {**_adjustment(), **stale})
        self.assertEqual(response.status_code, 409)

        week = self.refresh()
        self.assertEqual(week.effective_hours, Decimal("38"))
        self.assertEqual(week.status, "needs_confirmation")
        self.assertEqual(self.week.adjustments.count(), 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)
        self.assertEqual(self.week.events.count(), 0)

    def test_conflict_page_compares_saved_values_and_escapes_rejected_input(self):
        stale = self.meta()  # this tab saw 40.00 at rev1
        self.saved_adjustment(1)  # a competing save: 38.00 at rev2
        response = self.client.post(self.url('workweek_add_adjustment'), {
            **_adjustment(hours="-2", note="<script>alert(1)</script>"),
            **stale})
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("Location", response.headers)  # no values travel in a URL
        html = response.content.decode()
        # The rejected note is shown escaped, never as live markup.
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("Your unsaved entry", html)
        self.assertIn("38.00", html)   # saved now
        self.assertIn("40.00", html)   # what this form was showing (display only)
        self.assertIn("Review the saved week and edit again", html)
        self.assertIn("Discard this proposal", html)
        week = self.refresh()
        self.assertEqual(week.effective_hours, Decimal("38"))
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)  # only the winner

    def test_fresh_reviewed_confirmation_after_conflict_succeeds(self):
        stale = self.meta()
        self.saved_adjustment(1)  # competing save: 38.00 at rev2
        response = self.client.post(self.url('workweek_confirm'), stale)
        self.assertEqual(response.status_code, 409)
        # The owner reloads, reviews the 38 and re-applies as a fresh edit.
        response = self.client.post(self.url('workweek_confirm'),
                                    self.meta(), follow=True)
        self.assertContains(response, "confirmed.")
        week = self.refresh()
        self.assertEqual(week.status, "confirmed")
        self.assertEqual(week.effective_hours, Decimal("38"))
        self.assertEqual(week.revision, 3)
        self.assertEqual(WeekChangeReceipt.objects.count(), 2)


class ReplayAndChangedRetryTests(WeekFormProtectionTestBase):
    def test_exact_repeat_creates_one_receipt(self):
        payload = {**_adjustment(), **self.meta()}
        self.client.post(self.url('workweek_add_adjustment'), payload)
        response = self.client.post(self.url('workweek_add_adjustment'),
                                    payload, follow=True)
        self.assertContains(response, "already saved")
        week = self.refresh()
        self.assertEqual(week.effective_hours, Decimal("38"))
        self.assertEqual(week.revision, 2)
        self.assertEqual(self.week.adjustments.count(), 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_identical_confirm_retry_returns_its_saved_outcome(self):
        meta = self.meta()
        self.client.post(self.url('workweek_confirm'), meta)
        response = self.client.post(self.url('workweek_confirm'), meta,
                                    follow=True)
        self.assertContains(response, "already recorded")
        week = self.refresh()
        self.assertEqual(week.status, "confirmed")
        self.assertEqual(week.revision, 2)
        self.assertEqual(self.week.events.count(), 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_changed_retry_is_refused_and_asks_for_review(self):
        meta = self.meta()
        self.client.post(self.url('workweek_add_adjustment'),
                         {**_adjustment(), **meta})
        response = self.client.post(self.url('workweek_add_adjustment'),
                                    {**_adjustment(hours="-3", note="changed"),
                                     **meta}, follow=True)
        self.assertContains(response, "Review the saved week")
        week = self.refresh()
        self.assertEqual(week.effective_hours, Decimal("38"))
        self.assertEqual(week.revision, 2)
        self.assertEqual(self.week.adjustments.count(), 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_receipt_records_browser_source_and_authenticated_actor(self):
        self.client.post(self.url('workweek_add_adjustment'),
                         {**_adjustment(), **self.meta()})
        receipt = WeekChangeReceipt.objects.get()
        self.assertEqual(receipt.source, "browser")
        self.assertEqual(receipt.actor_user_id, self.owner.pk)
        self.assertEqual(receipt.actor_username, self.owner.username)
        self.assertEqual(receipt.old_revision, 1)
        self.assertEqual(receipt.new_revision, 2)


class MetadataFailureTests(WeekFormProtectionTestBase):
    """Missing or malformed write credentials fail safely on every ordinary
    action — even a legacy POST — and the revision is never inferred."""

    def ordinary_actions(self):
        return [
            (self.url('workweek_confirm'), {}),
            (self.url('workweek_add_adjustment'), _adjustment()),
            (self.url('workweek_skip'), {'reason': 'Away'}),
            (self.url('workweek_reopen'), {'reason': 'Back', 'confirm': 'on'}),
            (self.url('workweek_correct'), {'reason': 'Fix hours'}),
        ]

    def test_missing_metadata_fails_safely_everywhere(self):
        for url, data in self.ordinary_actions():
            response = self.client.post(url, data, follow=True)
            self.assertContains(response, "saved-week protection")
        week = self.refresh()
        self.assertEqual((week.status, week.effective_hours, week.revision),
                         ("needs_confirmation", Decimal("40"), 1))
        self.assertEqual(self.week.adjustments.count(), 0)
        self.assertEqual(self.week.events.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_forged_metadata_is_refused(self):
        good = self.meta()
        for bad in (
            {'submission_id': "not-a-uuid"},
            {'submission_id': ""},
            {'expected_revision': "0"},
            {'expected_revision': "-1"},
            {'expected_revision': ""},
            {'expected_revision': "abc"},
        ):
            payload = {**good, **bad}
            response = self.client.post(self.url('workweek_add_adjustment'),
                                        {**_adjustment(), **payload}, follow=True)
            self.assertContains(response, "saved-week protection")
        # A changed revision breaks the proof. Only genuine stale forms
        # get the comparison page.
        response = self.client.post(self.url('workweek_add_adjustment'),
                                    {**_adjustment(), **good,
                                     'expected_revision': "40"}, follow=True)
        self.assertContains(response, "saved-week protection")
        week = self.refresh()
        self.assertEqual(week.effective_hours, Decimal("40"))
        self.assertEqual(week.revision, 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)


class SkipReopenCorrectionTests(WeekFormProtectionTestBase):
    def test_skip_then_reopen_round_trip_with_credentials(self):
        self.client.post(self.url('workweek_skip'),
                         {'reason': 'Training week',
                          **self.meta(needle='id="skip-reason"')}, follow=True)
        week = self.refresh()
        self.assertEqual((week.status, week.revision), ("skipped", 2))
        self.client.post(self.url('workweek_reopen'),
                         {'reason': 'Actually worked', 'confirm': 'on',
                          **self.meta(needle='name="confirm"')}, follow=True)
        week = self.refresh()
        self.assertEqual((week.status, week.revision), ("needs_confirmation", 3))
        self.assertEqual(WeekChangeReceipt.objects.count(), 2)
        self.assertEqual(self.event_actions(), ['skip', 'reopen'])

    def test_stale_skip_is_refused(self):
        meta = self.meta(needle='id="skip-reason"')  # rendered at rev1
        self.saved_adjustment(1)  # a competing edit: rev2
        response = self.client.post(self.url('workweek_skip'),
                                    {'reason': 'Away', **meta})
        self.assertEqual(response.status_code, 409)
        week = self.refresh()
        self.assertEqual(week.status, "needs_confirmation")
        self.assertEqual(week.effective_hours, Decimal("38"))
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)  # only the winner

    def test_stale_reopen_is_refused(self):
        self.service_change(OP_SKIP, 1, {'reason': 'Away'})  # skipped, rev2
        meta = self.meta(needle='name="confirm"')  # rendered at rev2
        self.service_change(OP_REOPEN, 2, {'reason': 'Back'})  # reopened, rev3
        response = self.client.post(self.url('workweek_reopen'),
                                    {'reason': 'Back too', 'confirm': 'on', **meta})
        self.assertEqual(response.status_code, 409)
        week = self.refresh()
        self.assertEqual(week.status, "needs_confirmation")
        self.assertEqual(week.revision, 3)
        self.assertEqual(WeekChangeReceipt.objects.count(), 2)  # both service wins
        self.assertEqual(self.event_actions(), ['skip', 'reopen'])

    def test_reopen_without_acknowledgment_is_refused_by_validation(self):
        self.service_change(OP_SKIP, 1, {'reason': 'Away'})
        response = self.client.post(self.url('workweek_reopen'),
                                    {'reason': 'Back', **self.meta(needle='name="confirm"')})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "This field is required")
        week = self.refresh()
        self.assertEqual((week.status, week.revision), ("skipped", 2))
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)  # only the service skip

    def test_correction_with_credentials_reopens_for_editing(self):
        confirm_week(self.week, actor='owner')  # plain service confirm: rev stays 1
        self.client.post(self.url('workweek_correct'),
                         {'reason': 'Two hours wrong',
                          **self.meta(needle='Change confirmed hours')},
                         follow=True)
        week = self.refresh()
        self.assertEqual((week.status, week.revision), ("needs_confirmation", 2))
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)
        self.assertEqual(self.event_actions(), ['confirm', 'correction_start'])

    def test_stale_correction_shows_conflict_and_keeps_saved_hours(self):
        self.service_change(OP_CONFIRM, 1)  # confirmed, rev2
        meta = self.meta(needle='Change confirmed hours')  # rendered at rev2
        self.service_change(OP_START_CORRECTION, 2,
                            {'reason': 'Someone else edited'})  # rev3
        response = self.client.post(self.url('workweek_correct'),
                                    {'reason': 'Two hours wrong', **meta})
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "Two hours wrong", status_code=409)
        week = self.refresh()
        self.assertEqual(week.status, "needs_confirmation")
        self.assertEqual(week.effective_hours, Decimal("40"))
        self.assertEqual(WeekChangeReceipt.objects.count(), 2)  # both service wins

    def test_invoice_held_week_refuses_ordinary_correction(self):
        confirm_week(self.week, actor='owner')
        meta = self.meta(needle='Change confirmed hours')
        EffectiveRate.objects.create(engagement=self.engagement,
                                     effective_from=dt.date(2026, 9, 1),
                                     hourly_cents=10000)
        invoice = create_draft(self.customer)
        add_allocation(invoice, self.week)
        response = self.client.post(self.url('workweek_correct'), {
            'reason': 'want to edit', **meta,
        }, follow=True)
        self.assertNotContains(response, 'could not verify this form')
        self.assertContains(response, "held by an invoice")
        week = self.refresh()
        self.assertEqual(week.status, "confirmed")
        self.assertEqual(week.revision, 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)


class FormFlowTests(WeekFormProtectionTestBase):
    def test_invalid_adjustment_keeps_values_without_a_revision_bump(self):
        meta = self.meta()
        response = self.client.post(self.url('workweek_confirm'), {
            'service_date': MONDAY.isoformat(), 'category': '', 'hours': '-2',
            'note': 'Keep this note', **meta})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Keep this note')
        week = self.refresh()
        self.assertEqual((week.revision, week.effective_hours), (1, Decimal("40")))
        self.assertEqual(self.week.adjustments.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)
        # The re-rendered page carries fresh credentials for the same revision.
        fresh = _meta_from_html(response.content.decode(), 'id="confirm-hours"')
        self.assertEqual(fresh['expected_revision'], '1')
        self.assertNotEqual(fresh['submission_id'], meta['submission_id'])

    def test_no_js_post_flow_confirms_the_week(self):
        # Plain form POSTs (what a browser without JavaScript sends).
        self.client.post(self.url('workweek_add_adjustment'),
                         {**_adjustment(), **self.meta()}, follow=True)
        self.client.post(self.url('workweek_confirm'), self.meta(), follow=True)
        week = self.refresh()
        self.assertEqual((week.status, week.effective_hours),
                         ("confirmed", Decimal("38")))

    def test_expired_login_blocks_the_write(self):
        meta = self.meta()
        self.client.logout()
        response = self.client.post(self.url('workweek_add_adjustment'),
                                    {**_adjustment(), **meta})
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response.headers.get("Location", ""))
        week = self.refresh()
        self.assertEqual(week.effective_hours, Decimal("40"))
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)
