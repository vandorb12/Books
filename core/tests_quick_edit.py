"""M10-007 acceptance tests — edit an unconfirmed week from the Work calendar.

Controlling documents: M10_007_TICKET.md; M10_ROADMAP §Edit week, §Owner
decisions after the prototypes and §Acceptance examples; DECISIONS.md
DEC-WORK-REVIEW-002 and DEC-WORK-MANUAL-009; PERMISSIONS.md (Submission,
enforcement rules 1-2); M10_001_TICKET.md (atomic revision claim, receipt,
replay); M10_006_TICKET.md (the daily plan this shortcut reuses); AGENTS.md
rules 2, 5 and 7.

Synthetic books only, isolated storage, no owner data, no migration, no ledger
posting, no rate change. Covers: Tuesday 8→6 and Thursday 8→10 keeping two dated
reasons at a pending 40; weekend time; decimals; an invalid final row; an
unchanged save writing nothing; exact replay and changed reuse of a submission;
the stale 40→38 conflict; a concurrent invoice hold; a direct POST to protected
work; previously confirmed work staying in the correction flow; full rollback
when a write fails halfway; and the read-only calendar Week view that carries
the explicit Edit week control and returns to the same date and filters.
"""

import datetime as dt
import re
import uuid
from decimal import Decimal
from html import unescape
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlparse

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from .daily_entry import (
    DailyEntryError, build_quick_edit_plan, prior_confirmation,
    quick_edit_block_reason, quick_edit_eligible,
)
from .invoices import add_allocation, create_draft
from .models import (
    Client, EffectiveRate, Engagement, Invoice, InvoiceWorkAllocation,
    LegacyCoverage, LegacyInvoice, WeekChangeReceipt, WorkAdjustment, WorkWeek,
    WorkWeekEvent,
    WORK_WEEK_CONFIRMED, WORK_WEEK_NEEDS_CONFIRMATION,
)
from .tests_m2_001 import _make_base, _make_owner
from .tests_workweek_navigation import _meta_from_html
from .week_changes import (
    OP_CONFIRM, OP_QUICK_EDIT, OP_REOPEN, OP_START_CORRECTION, WeekChangeConflict,
    WeekSubmissionReuse, execute_week_change,
)
from .workweeks import confirm_week, skip_week

MONDAY = dt.date(2026, 12, 7)          # a Monday
OWNER_PASSWORD = "test-password-12345"


def _day(offset):
    return MONDAY + dt.timedelta(days=offset)


def _week(engagement, baseline="40", start=MONDAY, span=6):
    """A stored week: span 6 is the M10-004 Monday–Sunday shape, 4 the legacy one."""
    return WorkWeek.objects.create(
        engagement=engagement,
        service_start_date=start,
        service_end_date=start + dt.timedelta(days=span),
        baseline_hours=Decimal(baseline),
    )


def _saved_week(overrides=None):
    """Every service day prefilled with the hours the editor shows as saved.

    `overrides` maps a day offset to (hours, category, note).
    """
    overrides = overrides or {}
    entries = []
    for offset in range(7):
        day = _day(offset)
        if offset in overrides:
            value = overrides[offset]
            entries.append({"service_date": day, "hours": Decimal(value[0]),
                            "category": value[1] if len(value) > 1 else "",
                            "note": value[2] if len(value) > 2 else ""})
        else:
            entries.append({"service_date": day, "hours": Decimal("8" if offset < 5 else "0"),
                            "category": "", "note": ""})
    return entries


def _command(week, user, days, submission_id=None, expected_revision=None):
    return execute_week_change(
        week_id=week.pk,
        expected_revision=(week.revision if expected_revision is None
                           else expected_revision),
        user=user,
        submission_id=submission_id or uuid.uuid4(),
        operation=OP_QUICK_EDIT,
        payload={"days": days},
        source="service",
    )


def _query(location):
    """The query of a redirect target, compared as data rather than as a string."""
    return parse_qs(urlparse(location).query)


class QuickEditEligibilityTest(TestCase):
    """Only a never-confirmed week with known daily hours may use the shortcut."""

    def setUp(self):
        _, self.customer, _, self.engagement = _make_base()
        self.owner = _make_owner()

    def test_a_saved_unconfirmed_week_is_open(self):
        week = _week(self.engagement)
        self.assertTrue(quick_edit_eligible(week))
        self.assertIsNone(quick_edit_block_reason(week))
        self.assertFalse(prior_confirmation(week))

    def test_a_confirmed_week_keeps_the_correction_path(self):
        week = _week(self.engagement)
        confirm_week(week, actor="owner")
        self.assertFalse(quick_edit_eligible(week))
        self.assertIn("Change confirmed hours", quick_edit_block_reason(week))
        with self.assertRaises(DailyEntryError):
            build_quick_edit_plan(week, _saved_week({1: ("6", "Vacation")}))
        week.refresh_from_db()
        self.assertEqual(week.status, WORK_WEEK_CONFIRMED)
        self.assertEqual(week.revision, 1)

    def test_prior_confirmation_still_blocks_a_week_already_in_correction(self):
        """M10_007_TICKET: 'prior confirmation even after correction starts'."""
        week = _week(self.engagement)
        confirm_week(week, actor="owner")
        execute_week_change(
            week_id=week.pk, expected_revision=week.revision, user=self.owner,
            submission_id=uuid.uuid4(), operation=OP_START_CORRECTION,
            payload={"reason": "Tuesday was entered wrong"}, source="browser")
        week.refresh_from_db()
        self.assertEqual(week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertTrue(prior_confirmation(week))
        self.assertFalse(quick_edit_eligible(week))
        self.assertIn("confirmed before", quick_edit_block_reason(week))

    def test_skipped_held_and_legacy_covered_weeks_keep_their_controls(self):
        skipped = _week(self.engagement)
        skip_week(skipped, actor="owner", reason="Away")
        self.assertFalse(quick_edit_eligible(skipped))
        self.assertIn("skipped", quick_edit_block_reason(skipped))

        EffectiveRate.objects.create(engagement=self.engagement,
                                     effective_from=MONDAY - dt.timedelta(days=7),
                                     hourly_cents=10000)
        held = _week(self.engagement, start=MONDAY + dt.timedelta(days=7))
        confirm_week(held, actor="owner")
        add_allocation(create_draft(self.customer), held)
        self.assertFalse(quick_edit_eligible(held))
        self.assertIn("held by an invoice", quick_edit_block_reason(held))

        legacy = LegacyInvoice.objects.create(
            client=self.customer, original_id="OLD-1", number="OLD-1",
            evidence_source="prior book")
        covered = _week(self.engagement, start=MONDAY + dt.timedelta(days=14))
        LegacyCoverage.objects.create(legacy_invoice=legacy, week=covered,
                                      is_reviewed=True)
        self.assertFalse(quick_edit_eligible(covered))
        self.assertIn("legacy invoice", quick_edit_block_reason(covered))

    def test_unknown_daily_hours_are_refused(self):
        """A weekly-only total and a legacy Monday–Friday span invent no days."""
        weekly_only = _week(self.engagement, baseline="32")
        self.assertFalse(quick_edit_eligible(weekly_only))
        self.assertIn("only known as a weekly total",
                      quick_edit_block_reason(weekly_only))
        legacy_span = _week(self.engagement, span=4,
                            start=MONDAY + dt.timedelta(days=7))
        self.assertFalse(quick_edit_eligible(legacy_span))
        self.assertIn("only known as a weekly total",
                      quick_edit_block_reason(legacy_span))

    def test_a_reopened_skipped_week_never_confirmed_is_open(self):
        week = _week(self.engagement)
        skip_week(week, actor="owner", reason="Away")
        execute_week_change(
            week_id=week.pk, expected_revision=week.revision, user=self.owner,
            submission_id=uuid.uuid4(), operation=OP_REOPEN,
            payload={"reason": "Back to work"}, source="browser")
        week.refresh_from_db()
        self.assertEqual(week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertTrue(quick_edit_eligible(week))


class QuickEditCommandTest(TestCase):
    """006's plan through the atomic week command, as its own operation."""

    def setUp(self):
        _, self.customer, _, self.engagement = _make_base()
        self.owner = _make_owner()
        self.week = _week(self.engagement)

    def test_tuesday_down_and_thursday_up_keep_both_dated_reasons(self):
        """M10_ROADMAP §Acceptance examples: 8→6 Vacation and 8→10 Extra work."""
        result = _command(self.week, self.owner, _saved_week({
            1: ("6", "Vacation", "Doctor"), 3: ("10", "Extra work", "Server move")}))
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("40"))
        self.assertEqual(self.week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertIsNone(self.week.confirmed_at)
        self.assertEqual(self.week.revision, 2)
        self.assertEqual(self.week.adjustments.count(), 2)
        dated = {a.service_date: (a.hours, a.category, a.note)
                 for a in self.week.adjustments.all()}
        self.assertEqual(dated[_day(1)], (Decimal("-2.00"), "Vacation", "Doctor"))
        self.assertEqual(dated[_day(3)], (Decimal("2.00"), "Extra work", "Server move"))
        self.assertFalse(result.replayed)
        self.assertFalse(result.unchanged)
        self.assertIsNone(result.event)
        self.assertEqual(len(result.adjustments), 2)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)
        receipt = WeekChangeReceipt.objects.get()
        self.assertEqual(receipt.operation, OP_QUICK_EDIT)
        self.assertEqual((receipt.old_revision, receipt.new_revision), (1, 2))
        self.assertEqual((receipt.old_status, receipt.new_status),
                         (WORK_WEEK_NEEDS_CONFIRMATION, WORK_WEEK_NEEDS_CONFIRMATION))
        self.assertEqual((receipt.old_effective_hours, receipt.new_effective_hours),
                         (Decimal("40.00"), Decimal("40.00")))
        self.assertEqual(len(receipt.adjustment_ids), 2)
        self.assertEqual(receipt.event_ids, [])
        self.assertIn(_day(1).isoformat(), receipt.reason)
        self.assertIn(_day(3).isoformat(), receipt.reason)
        self.assertEqual(self.week.events.count(), 0)

    def test_weekend_time_is_recorded_on_its_actual_date(self):
        _command(self.week, self.owner, _saved_week({5: ("4", "Extra work")}))
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("44"))
        dated = {a.service_date: a.hours for a in self.week.adjustments.all()}
        self.assertEqual(dated, {_day(5): Decimal("4.00")})

    def test_decimals_are_kept_exactly(self):
        _command(self.week, self.owner, _saved_week({
            0: ("7.25", "Sick / Personal"), 2: ("8.5", "Extra work")}))
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("39.75"))
        dated = {a.service_date: a.hours for a in self.week.adjustments.all()}
        self.assertEqual(dated[_day(0)], Decimal("-0.75"))
        self.assertEqual(dated[_day(2)], Decimal("0.50"))

    def test_an_unchanged_save_records_no_adjustment_and_no_revision(self):
        result = _command(self.week, self.owner, _saved_week())
        self.week.refresh_from_db()
        self.assertTrue(result.unchanged)
        self.assertIsNone(result.receipt)
        self.assertEqual(result.adjustments, [])
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(self.week.effective_hours, Decimal("40"))
        self.assertEqual(self.week.adjustments.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)
        self.assertEqual(self.week.events.count(), 0)

    def test_a_changed_day_without_a_category_writes_nothing(self):
        with self.assertRaises(DailyEntryError):
            _command(self.week, self.owner, _saved_week({1: ("6",)}))
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(self.week.adjustments.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_the_shortcut_never_confirms_and_refuses_a_confirm_flag(self):
        with self.assertRaises(ValidationError) as caught:
            execute_week_change(
                week_id=self.week.pk, expected_revision=self.week.revision,
                user=self.owner, submission_id=uuid.uuid4(), operation=OP_QUICK_EDIT,
                payload={"days": _saved_week({1: ("6", "Vacation")}), "confirm": True},
                source="service")
        self.assertIn("Unknown week-edit field", " ".join(caught.exception.messages))
        self.week.refresh_from_db()
        self.assertEqual(self.week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(self.week.adjustments.count(), 0)

    def test_an_identical_retry_replays_its_own_outcome(self):
        """The same submission id, the same content and the revision it was
        rendered against: the recorded outcome comes back, with nothing re-applied."""
        submission = uuid.uuid4()
        days = _saved_week({1: ("6", "Vacation")})
        first = _command(self.week, self.owner, days, submission_id=submission)
        again = _command(self.week, self.owner, days, submission_id=submission,
                         expected_revision=1)
        self.assertTrue(again.replayed)
        self.assertEqual(again.receipt.pk, first.receipt.pk)
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        self.assertEqual(self.week.revision, 2)
        self.assertEqual(self.week.adjustments.count(), 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_changed_content_under_an_accepted_submission_id_is_refused(self):
        submission = uuid.uuid4()
        _command(self.week, self.owner, _saved_week({1: ("6", "Vacation")}),
                 submission_id=submission)
        with self.assertRaises(WeekSubmissionReuse):
            _command(self.week, self.owner, _saved_week({1: ("6", "Sick / Personal")}),
                     submission_id=submission, expected_revision=2)
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        self.assertEqual(self.week.revision, 2)
        self.assertEqual(self.week.adjustments.count(), 1)

    def test_a_stale_edit_is_a_conflict_and_the_saved_hours_stand(self):
        """Two sessions see 40. One saves −2; the other's −2 cannot also apply."""
        _command(self.week, self.owner, _saved_week({1: ("6", "Vacation")}))
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        with self.assertRaises(WeekChangeConflict):
            _command(self.week, self.owner, _saved_week({3: ("6", "Vacation")}),
                     expected_revision=1)
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        self.assertEqual(self.week.revision, 2)
        self.assertEqual(self.week.adjustments.count(), 1)

    def test_protection_added_after_the_page_opened_is_caught_after_the_claim(self):
        """Eligibility is rechecked on the row the command just claimed."""
        legacy = LegacyInvoice.objects.create(
            client=self.customer, original_id="OLD-2", number="OLD-2",
            evidence_source="prior book")
        LegacyCoverage.objects.create(legacy_invoice=legacy, week=self.week,
                                      is_reviewed=True)
        with self.assertRaises(ValidationError):
            _command(self.week, self.owner, _saved_week({1: ("6", "Vacation")}))
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(self.week.adjustments.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_a_concurrent_invoice_hold_blocks_the_change(self):
        """M10_ROADMAP §Acceptance examples: the week was held while this page
        was open. The claim is refused, or the domain check on the claimed row
        is, and nothing is written either way."""
        EffectiveRate.objects.create(engagement=self.engagement,
                                     effective_from=MONDAY - dt.timedelta(days=7),
                                     hourly_cents=10000)
        opened_at = self.week.revision
        # Held through the ordinary command: the week moved to revision 2.
        execute_week_change(
            week_id=self.week.pk, expected_revision=self.week.revision,
            user=self.owner, submission_id=uuid.uuid4(), operation=OP_CONFIRM,
            payload=None, source="browser")
        self.week.refresh_from_db()
        add_allocation(create_draft(self.customer), self.week)
        with self.assertRaises(WeekChangeConflict):
            _command(self.week, self.owner, _saved_week({1: ("6", "Vacation")}),
                     expected_revision=opened_at)
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("40"))
        self.assertEqual(self.week.status, WORK_WEEK_CONFIRMED)
        self.assertEqual(self.week.adjustments.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)   # the other session's

    def test_a_hold_that_arrived_without_moving_the_revision_is_refused_too(self):
        """The post-claim domain check is the second guard, not the claim alone."""
        EffectiveRate.objects.create(engagement=self.engagement,
                                     effective_from=MONDAY - dt.timedelta(days=7),
                                     hourly_cents=10000)
        confirm_week(self.week, actor="owner")     # domain call, no revision move
        add_allocation(create_draft(self.customer), self.week)
        with self.assertRaises(ValidationError):
            _command(self.week, self.owner, _saved_week({1: ("6", "Vacation")}),
                     expected_revision=1)
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(self.week.effective_hours, Decimal("40"))
        self.assertEqual(self.week.adjustments.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_a_failure_halfway_through_the_batch_writes_nothing(self):
        import core.week_changes as command_module
        real = command_module.add_adjustment
        calls = []

        def flaky(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2:
                raise RuntimeError("simulated write failure")
            return real(*args, **kwargs)

        with mock.patch.object(command_module, "add_adjustment", side_effect=flaky):
            with self.assertRaises(RuntimeError):
                _command(self.week, self.owner, _saved_week({
                    1: ("6", "Vacation"), 3: ("10", "Extra work")}))
        self.assertEqual(len(calls), 2)
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(self.week.effective_hours, Decimal("40"))
        self.assertEqual(self.week.adjustments.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)


class QuickEditCalendarViewTest(TestCase):
    """The Week view carries the explicit control; everything else stays read-only."""

    def setUp(self):
        _, self.customer, _, self.engagement = _make_base()
        self.owner = _make_owner()
        self.client.force_login(self.owner)
        self.week = _week(self.engagement)

    def counts(self):
        return {model.__name__: model.objects.count() for model in (
            WorkWeek, WorkAdjustment, WorkWeekEvent, WeekChangeReceipt, Invoice,
            InvoiceWorkAllocation)}

    def cal(self, **params):
        return self.client.get(
            f"{reverse('work_calendar')}?{urlencode(params)}")

    def body(self, response):
        return response.content.decode()

    def test_edit_week_appears_only_for_the_week_the_shortcut_may_reach(self):
        """Same week, three engagements: only the open one gets the control."""
        after_hours = Engagement.objects.create(
            client=self.customer, service=self.engagement.service,
            description="After hours", expected_weekly_hours=Decimal("40"))
        night_client = Client.objects.create(name="Night Co")
        night = Engagement.objects.create(
            client=night_client, service=self.engagement.service,
            description="Night cover", expected_weekly_hours=Decimal("40"))
        confirmed = _week(after_hours)
        confirm_week(confirmed, actor="owner")
        covered = _week(night)
        legacy = LegacyInvoice.objects.create(
            client=night_client, original_id="OLD-3", number="OLD-3",
            evidence_source="prior book")
        LegacyCoverage.objects.create(legacy_invoice=legacy, week=covered,
                                      is_reviewed=True)
        html = self.body(self.cal(view="week", date=MONDAY.isoformat()))
        self.assertIn(f"edit={self.week.pk}", html)
        self.assertEqual(html.count('class="cal-editbtn"'), 1)
        self.assertNotIn(f"edit={confirmed.pk}", html)
        self.assertNotIn(f"edit={covered.pk}", html)

    def test_the_week_get_writes_nothing_and_shows_the_seven_saved_days(self):
        before = self.counts()
        response = self.cal(view="week", date=MONDAY.isoformat(),
                            edit=self.week.pk)
        self.assertEqual(response.status_code, 200)
        html = self.body(response)
        for offset in range(7):
            self.assertIn(_day(offset).isoformat(), html)
        self.assertIn('id="week-editor"', html)
        self.assertIn("saved 8.00 h", html)
        self.assertIn("Save changes", html)
        self.assertIn("does <strong>not</strong> confirm this week", html)
        self.assertNotIn('name="intent"', html)
        self.assertEqual(self.counts(), before)

    def test_every_day_has_a_keyboard_label_and_the_leave_offer_exists(self):
        html = self.body(self.cal(view="week", date=MONDAY.isoformat(),
                                  edit=self.week.pk))
        for offset in range(7):
            self.assertIn(f'for="id_hours_{offset}"', html)
            self.assertIn(f'for="id_category_{offset}"', html)
            self.assertIn(f'for="id_note_{offset}"', html)
        for control in ("cal-leave-save", "cal-leave-discard", "cal-leave-keep"):
            self.assertIn(f'id="{control}"', html)
        self.assertIn("Discard and leave", html)
        self.assertIn("Keep editing", html)

    def test_month_and_day_views_carry_no_editor_control(self):
        for view in ("month", "day"):
            html = self.body(self.cal(view=view, date=MONDAY.isoformat()))
            self.assertNotIn('class="cal-editbtn"', html)
            self.assertNotIn('id="week-editor"', html)

    def test_an_unknown_or_protected_edit_target_is_announced_without_an_editor(self):
        confirmed = _week(self.engagement, start=MONDAY + dt.timedelta(days=7))
        confirm_week(confirmed, actor="owner")
        for target in (999999, confirmed.pk):
            before = self.counts()
            html = self.body(self.cal(view="week", date=MONDAY.isoformat(),
                                      edit=target))
            self.assertNotIn('id="week-editor"', html)
            self.assertIn("messages", html)
            self.assertEqual(self.counts(), before)

    def test_a_client_filter_keeps_other_clients_read_only(self):
        other_client = Client.objects.create(name="Other Co")
        other_engagement = Engagement.objects.create(
            client=other_client, service=self.engagement.service,
            description="Night cover", expected_weekly_hours=Decimal("40"))
        theirs = _week(other_engagement)
        html = self.body(self.cal(view="week", date=MONDAY.isoformat(),
                                  client=self.customer.pk))
        self.assertIn(f"edit={self.week.pk}", html)
        self.assertNotIn(f"edit={theirs.pk}", html)

    def test_the_editor_link_and_the_return_controls_keep_the_active_selection(self):
        """Opening, cancelling and saving must not change what is being viewed."""
        html = self.body(self.cal(view="week", date=MONDAY.isoformat(),
                                  client=self.customer.pk,
                                  engagement=self.engagement.pk))
        link = re.search(r'href="([^"]*edit=%d)"' % self.week.pk, html)
        self.assertIsNotNone(link)
        query = _query(unescape(link.group(1)))
        self.assertEqual(query.get("view"), ["week"])
        self.assertEqual(query.get("date"), [MONDAY.isoformat()])
        self.assertEqual(query.get("client"), [str(self.customer.pk)])
        self.assertEqual(query.get("engagement"), [str(self.engagement.pk)])

        html = self.body(self.client.get(unescape(link.group(1))))
        cancel = re.search(r'class="cal-cancel" href="([^"]+)"', html)
        self.assertIsNotNone(cancel)
        query = _query(unescape(cancel.group(1)))
        self.assertEqual(query.get("view"), ["week"])
        self.assertEqual(query.get("date"), [MONDAY.isoformat()])
        self.assertEqual(query.get("client"), [str(self.customer.pk)])
        self.assertEqual(query.get("engagement"), [str(self.engagement.pk)])
        for name, value in (("cal_view", "week"), ("cal_date", MONDAY.isoformat()),
                            ("cal_client", str(self.customer.pk)),
                            ("cal_engagement", str(self.engagement.pk))):
            self.assertIn(f'name="{name}" value="{value}"', html)


class QuickEditBrowserTest(TestCase):
    """The editor's save path exactly as a browser returns it, JavaScript or not."""

    def setUp(self):
        _, self.customer, _, self.engagement = _make_base()
        self.owner = _make_owner()
        self.client.force_login(self.owner)
        self.week = _week(self.engagement)

    def editor_url(self, **filters):
        params = {"view": "week", "date": MONDAY.isoformat(), "edit": self.week.pk}
        params.update(filters)
        return f"{reverse('work_calendar')}?{urlencode(params)}"

    def save_url(self, week=None):
        return reverse("workweek_quick_edit", args=[(week or self.week).pk])

    def html(self, **filters):
        return self.client.get(self.editor_url(**filters)).content.decode()

    def meta(self, **filters):
        # The needle must sit inside the editor's own markup, not in its <form> tag.
        return _meta_from_html(self.html(**filters), 'name="cal_view"')

    def post(self, hours=None, categories=None, notes=None, meta=None, **filters):
        """The rendered write credentials, the cal_* return parameters this page
        carried, and one prefilled field set per service day."""
        data = dict(meta if meta is not None else self.meta(**filters))
        data["cal_view"] = "week"
        data["cal_date"] = MONDAY.isoformat()
        if "client" in filters:
            data["cal_client"] = str(filters["client"])
        if "engagement" in filters:
            data["cal_engagement"] = str(filters["engagement"])
        for offset in range(7):
            data[f"hours_{offset}"] = (hours or {}).get(
                offset, "8" if offset < 5 else "0")
            data[f"category_{offset}"] = (categories or {}).get(offset, "")
            data[f"note_{offset}"] = (notes or {}).get(offset, "")
        return self.client.post(self.save_url(), data)

    def texts(self, response):
        from django.contrib import messages
        return " | ".join(str(m) for m in messages.get_messages(response.wsgi_request))

    def test_quick_edit_rejects_browser_confirmation_attempts_without_saving(self):
        revision = self.week.revision
        for key in ("intent", "confirm"):
            meta = {**self.meta(), key: "confirm"}
            self.assertEqual(self.post({1: "6"}, {1: "Vacation"}, meta=meta).status_code, 400)
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, revision)
        self.assertFalse(self.week.adjustments.exists())

    def test_save_then_leave_allows_only_local_routes(self):
        for url in ("//example.org/", "https://example.org/", "/\\example.org/", "/unknown/"):
            response = self.post(meta={**self.meta(), "leave_for": url})
            self.assertTrue(response["Location"].startswith("/work/calendar/?"))
        local = "/work/calendar/?view=month&date=2026-04-02"
        response = self.post(meta={**self.meta(), "leave_for": local})
        self.assertEqual(response["Location"], local)

    def test_save_returns_to_the_same_calendar_date_and_filters(self):
        filters = {"client": self.customer.pk, "engagement": self.engagement.pk}
        response = self.post({1: "6", 3: "10"}, {1: "Vacation", 3: "Extra work"},
                             **filters)
        self.assertEqual(response.status_code, 302)
        query = _query(response["Location"])
        self.assertEqual(query.get("view"), ["week"])
        self.assertEqual(query.get("date"), [MONDAY.isoformat()])
        self.assertEqual(query.get("client"), [str(self.customer.pk)])
        self.assertEqual(query.get("engagement"), [str(self.engagement.pk)])
        self.assertNotIn("edit", query)
        self.assertIn("40", self.texts(response))
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("40"))
        self.assertEqual(self.week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertEqual(self.week.revision, 2)
        self.assertEqual(self.week.adjustments.count(), 2)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_an_unchanged_save_records_nothing(self):
        response = self.post()
        self.assertEqual(response.status_code, 302)
        self.assertIn("already match", self.texts(response))
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(self.week.adjustments.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)
        self.assertEqual(self.week.events.count(), 0)

    def test_an_invalid_final_row_is_refused_and_kept_on_the_page(self):
        before = (self.week.revision, self.week.adjustments.count())
        response = self.post({6: "9.999"}, {6: "Extra work"})
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("at most two decimal places", html)
        self.assertIn('value="9.999"', html)          # the attempted value, kept
        self.assertIn('id="week-editor"', html)       # still editing the same week
        self.week.refresh_from_db()
        self.assertEqual((self.week.revision, self.week.adjustments.count()), before)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_a_changed_day_without_a_reason_is_refused(self):
        response = self.post({1: "6"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("Give a reason for the change", response.content.decode())
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(self.week.adjustments.count(), 0)

    def test_a_stale_page_shows_the_conflict_and_keeps_the_saved_hours(self):
        meta = self.meta()
        _command(self.week, self.owner, _saved_week({1: ("6", "Vacation")}))
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        response = self.post({1: "6", 3: "10"}, {1: "Vacation", 3: "Extra work"},
                             meta=meta)
        self.assertEqual(response.status_code, 409)
        html = response.content.decode()
        self.assertIn("Edit a week from the calendar", html)  # guide for this route
        self.assertIn("This week changed before your submission was saved", html)
        self.assertIn("38.00 hours", html)
        self.assertIn("it showed 40.00 hours", html)
        self.assertIn("Your unsaved entry", html)
        self.assertIn(_day(3).isoformat(), html)      # the attempted day is kept
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        self.assertEqual(self.week.revision, 2)
        self.assertEqual(self.week.adjustments.count(), 1)

    def test_the_same_save_twice_replays_its_own_outcome(self):
        meta = self.meta()
        first = self.post({1: "6"}, {1: "Vacation"}, meta=meta)
        again = self.post({1: "6"}, {1: "Vacation"}, meta=meta)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(again.status_code, 302)
        self.assertIn("already saved", self.texts(again))
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        self.assertEqual(self.week.revision, 2)
        self.assertEqual(self.week.adjustments.count(), 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_changed_hours_under_a_used_submission_id_are_refused(self):
        meta = self.meta()
        self.post({1: "6"}, {1: "Vacation"}, meta=meta)
        response = self.post({1: "6", 3: "10"}, {1: "Vacation", 3: "Extra work"},
                             meta=meta)
        self.assertEqual(response.status_code, 302)
        self.assertIn("already used for a different change", self.texts(response))
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        self.assertEqual(self.week.adjustments.count(), 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_a_direct_post_to_protected_work_writes_nothing(self):
        confirmed = _week(self.engagement, start=MONDAY + dt.timedelta(days=7))
        confirm_week(confirmed, actor="owner")
        skipped = _week(self.engagement, start=MONDAY + dt.timedelta(days=14))
        skip_week(skipped, actor="owner", reason="Away")
        weekly_only = _week(self.engagement, start=MONDAY + dt.timedelta(days=21),
                            baseline="32")
        for week in (confirmed, skipped, weekly_only):
            response = self.client.post(self.save_url(week), {
                "hours_0": "8", "hours_1": "6", "category_1": "Vacation"})
            self.assertRedirects(response, reverse("workweek_detail", args=[week.pk]))
            week.refresh_from_db()
            self.assertEqual(week.revision, 1)
            self.assertEqual(week.adjustments.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_missing_write_credentials_fail_closed(self):
        response = self.client.post(self.save_url(), {
            "hours_0": "8", "hours_1": "6", "category_1": "Vacation"})
        self.assertRedirects(response, reverse("workweek_detail", args=[self.week.pk]))
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(self.week.adjustments.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_cancel_and_a_plain_visit_of_the_save_target_write_nothing(self):
        html = self.html()
        cancel = re.search(r'class="cal-cancel" href="([^"]+)"', html)
        self.assertIsNotNone(cancel)
        before = {model.__name__: model.objects.count() for model in (
            WorkWeek, WorkAdjustment, WorkWeekEvent, WeekChangeReceipt)}
        self.assertEqual(self.client.get(cancel.group(1)).status_code, 200)
        response = self.client.get(self.save_url())
        self.assertEqual(response.status_code, 302)
        self.assertIn(f"edit={self.week.pk}", response["Location"])
        self.assertEqual({model.__name__: model.objects.count() for model in (
            WorkWeek, WorkAdjustment, WorkWeekEvent, WeekChangeReceipt)}, before)

    def test_the_editor_keeps_help_review_and_day_entry_reachable(self):
        """The shortcut adds a path, it does not replace the existing ones."""
        html = self.html()
        self.assertIn("Work calendar", html)                 # this page's own guide
        self.assertIn("/help/#hours", html)
        self.assertIn("Open week review", html)
        self.assertIn(f'href="/work/{self.week.pk}/daily/?cal_view=week'
                      f'&amp;cal_date={MONDAY.isoformat()}"', html)
        self.assertIn("Enter day by day instead", html)

    def test_a_refused_command_keeps_the_entered_values_and_writes_nothing(self):
        """A domain refusal on the claimed row is not a reason to lose the edit.

        M10_007_TICKET.md: "Keep attempted values on validation or conflict.
        Never resubmit them automatically against a new revision." The page comes
        back with the attempted hours and the refusal, on this revision's own
        freshly issued credentials, and the week is untouched.
        """
        import core.week_changes as command_module
        meta = self.meta()
        with mock.patch.object(
                command_module, "add_adjustment",
                side_effect=ValidationError(
                    ["Books could not apply this day to the saved week."])):
            response = self.post({1: "6"}, {1: "Vacation"}, meta=meta)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Books could not apply this day to the saved week.", html)
        self.assertIn("Edit a week from the calendar", html)   # this route's own guide
        self.assertIn('id="week-editor"', html)               # still the same editor
        self.assertIn('value="6"', html)                      # the attempted hours
        self.assertNotIn(meta["submission_id"], html)         # never reused
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(self.week.effective_hours, Decimal("40"))
        self.assertEqual(self.week.adjustments.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)
