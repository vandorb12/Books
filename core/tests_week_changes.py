"""M10-001 acceptance tests — transactional week edits and audit foundation
(synthetic data only, isolated storage).

Covers the M10_001_TICKET.md acceptance list:
two tabs at 40/rev1 (first saves −2; stale second confirm and stale second
adjustment rejected at 38/rev2), exact replay and changed-payload reuse,
offsetting entries with the same total, negative-confirm full rollback,
prohibited states (state rules, invoice hold, reviewed coverage), confirmed
correction and reconfirmation with preserved evidence, previous-receipt
replay after later changes, separate users with per-actor attribution, and
unauthenticated actors rejected. Plus: the append-only receipt guards, the
positive revision constraint, canonical payload validation, and the login
reference rule (a UUID, never a session secret).

No owner data, no invoice PDFs, no exports, no real database.
"""

import datetime
import os
import threading
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, connections, transaction
from django.test import TestCase, TransactionTestCase

from .models import (
    Business,
    Client,
    Engagement,
    Invoice,
    InvoiceWorkAllocation,
    LegacyCoverage,
    LegacyInvoice,
    Service,
    WeekChangeReceipt,
    WeekChangeReceiptImmutableError,
    WorkAdjustment,
    WorkWeek,
    WorkWeekEvent,
    WORK_WEEK_CONFIRMED,
    WORK_WEEK_NEEDS_CONFIRMATION,
    WORK_WEEK_SKIPPED,
)
from .week_changes import (
    OP_ADD_ADJUSTMENT,
    OP_CONFIRM,
    OP_REOPEN,
    OP_SKIP,
    OP_START_CORRECTION,
    WeekAuthorizationError,
    WeekChangeConflict,
    WeekSubmissionReuse,
    execute_week_change,
    payload_digest,
)
from .workweeks import WorkWeekServiceError, add_adjustment

User = get_user_model()
OWNER_PASSWORD = "test-password-12345"
MONDAY = datetime.date(2026, 9, 28)
TUESDAY = datetime.date(2026, 9, 29)
FRIDAY = datetime.date(2026, 10, 2)


def _make_base():
    """Create the minimum M1 records needed for work-week tests."""
    business = Business.objects.create(name="Test IT")
    client = Client.objects.create(name="Acme Test")
    service = Service.objects.create(name="IT Support")
    engagement = Engagement.objects.create(
        client=client,
        service=service,
        description="IT Support Services",
        expected_weekly_hours=Decimal("40"),
    )
    return business, client, service, engagement


def _make_week(engagement, baseline="40"):
    return WorkWeek.objects.create(
        engagement=engagement,
        service_start_date=MONDAY,
        service_end_date=FRIDAY,
        baseline_hours=Decimal(baseline),
    )


def _adjustment_payload(hours, service_date=TUESDAY, category="Sick / Personal",
                        note=""):
    return {
        "service_date": service_date,
        "category": category,
        "hours": Decimal(hours),
        "note": note,
    }


class WeekChangeTestBase(TestCase):
    """Shared synthetic fixture: one 40-hour week at revision 1, one owner."""

    def setUp(self):
        self.business, self.m1_client, self.service, self.engagement = _make_base()
        self.owner = User.objects.create_user(username="owner",
                                              password=OWNER_PASSWORD)
        self.week = _make_week(self.engagement)

    def execute(self, operation, *, week=None, expected_revision, user=None,
                submission_id=None, payload=None, **kwargs):
        return execute_week_change(
            week_id=(week or self.week).pk,
            expected_revision=expected_revision,
            user=user or self.owner,
            submission_id=submission_id or uuid.uuid4(),
            operation=operation,
            payload=payload,
            **kwargs,
        )

    def refresh(self, week=None):
        week = week or self.week
        week.refresh_from_db()
        return week


# --- the ticket's headline scenario ------------------------------------------

class TwoTabStaleWriteTests(WeekChangeTestBase):
    """Two tabs at 40/rev1. First saves −2. The stale second confirm and the
    stale second adjustment are both rejected at 38/rev2."""

    def test_revision_starts_at_one(self):
        self.assertEqual(self.week.revision, 1)

    def test_first_tab_saves_minus_two(self):
        result = self.execute(
            OP_ADD_ADJUSTMENT, expected_revision=1,
            payload=_adjustment_payload("-2"),
        )
        week = self.refresh()
        self.assertFalse(result.replayed)
        self.assertEqual(week.revision, 2)
        self.assertEqual(week.effective_hours, Decimal("38"))
        self.assertEqual(week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_stale_second_confirm_rejected_at_38_rev2(self):
        self.execute(OP_ADD_ADJUSTMENT, expected_revision=1,
                     payload=_adjustment_payload("-2"))
        with self.assertRaises(WeekChangeConflict):
            self.execute(OP_CONFIRM, expected_revision=1)
        week = self.refresh()
        self.assertEqual(week.effective_hours, Decimal("38"))
        self.assertEqual(week.revision, 2)
        self.assertEqual(week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertIsNone(week.confirmed_at)
        # The rejected confirm created no event and no receipt.
        self.assertEqual(WorkWeekEvent.objects.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_stale_second_adjustment_rejected_at_38_rev2(self):
        self.execute(OP_ADD_ADJUSTMENT, expected_revision=1,
                     payload=_adjustment_payload("-2"))
        with self.assertRaises(WeekChangeConflict):
            self.execute(
                OP_ADD_ADJUSTMENT, expected_revision=1,
                payload=_adjustment_payload("-3", category="Other"),
            )
        week = self.refresh()
        self.assertEqual(week.effective_hours, Decimal("38"))
        self.assertEqual(week.revision, 2)
        self.assertEqual(WorkAdjustment.objects.count(), 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_fresh_edit_after_reload_succeeds(self):
        self.execute(OP_ADD_ADJUSTMENT, expected_revision=1,
                     payload=_adjustment_payload("-2"))
        # The rejected tab reloads: it now sees 38/rev2 and re-applies fresh.
        result = self.execute(
            OP_ADD_ADJUSTMENT, expected_revision=2,
            payload=_adjustment_payload("-1", category="Other"),
        )
        week = self.refresh()
        self.assertFalse(result.replayed)
        self.assertEqual(week.effective_hours, Decimal("37"))
        self.assertEqual(week.revision, 3)


# --- replay and submission reuse ----------------------------------------------

class ReplayTests(WeekChangeTestBase):
    """An exact replay of an accepted command returns its original outcome
    without writing again, even after later changes."""

    def test_exact_replay_writes_nothing_new(self):
        submission = uuid.uuid4()
        payload = _adjustment_payload("-2")
        first = self.execute(OP_ADD_ADJUSTMENT, expected_revision=1,
                             submission_id=submission, payload=payload)
        again = self.execute(OP_ADD_ADJUSTMENT, expected_revision=1,
                             submission_id=submission, payload=payload)
        self.assertTrue(again.replayed)
        self.assertEqual(again.receipt.pk, first.receipt.pk)
        self.assertEqual(again.week.revision, 2)
        self.assertEqual(again.week.effective_hours, Decimal("38"))
        self.assertEqual(
            [a.pk for a in again.adjustments],
            [a.pk for a in first.adjustments],
        )
        self.assertEqual(WorkAdjustment.objects.count(), 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)
        self.assertEqual(self.refresh().revision, 2)

    def test_replay_after_later_change_returns_original_outcome(self):
        first_submission = uuid.uuid4()
        first = self.execute(
            OP_ADD_ADJUSTMENT, expected_revision=1,
            submission_id=first_submission, payload=_adjustment_payload("-2"),
        )
        confirm = self.execute(OP_CONFIRM, expected_revision=2)
        # The week moved on: 38 hours, confirmed, revision 3.
        week = self.refresh()
        self.assertEqual((week.revision, week.status), (3, WORK_WEEK_CONFIRMED))
        # Replaying the earlier submission still returns its original outcome
        # and does not touch the week, even though its expected revision is
        # no longer the standing one.
        replay = self.execute(
            OP_ADD_ADJUSTMENT, expected_revision=1,
            submission_id=first_submission, payload=_adjustment_payload("-2"),
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.receipt.pk, first.receipt.pk)
        self.assertEqual(replay.adjustments[0].pk, first.adjustments[0].pk)
        self.assertEqual(self.refresh().revision, 3)
        self.assertEqual(WeekChangeReceipt.objects.count(), 2)
        # Replaying the confirm returns its recorded event.
        replay_confirm = self.execute(OP_CONFIRM, expected_revision=2,
                                      submission_id=confirm.receipt.submission_id)
        self.assertTrue(replay_confirm.replayed)
        self.assertEqual(replay_confirm.event.pk, confirm.event.pk)
        self.assertEqual(WeekChangeReceipt.objects.count(), 2)
        self.assertEqual(WorkWeekEvent.objects.count(), 1)

    def test_replay_tolerates_username_change(self):
        submission = uuid.uuid4()
        first = self.execute(OP_ADD_ADJUSTMENT, expected_revision=1,
                             submission_id=submission,
                             payload=_adjustment_payload("-2"))
        self.owner.username = "owner-renamed"
        self.owner.save()
        replay = self.execute(OP_ADD_ADJUSTMENT, expected_revision=1,
                              submission_id=submission,
                              payload=_adjustment_payload("-2"))
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.receipt.pk, first.receipt.pk)
        # The receipt keeps the name at the time, not the new name.
        self.assertEqual(replay.receipt.actor_username, "owner")

    def test_changed_payload_reuse_refused(self):
        submission = uuid.uuid4()
        self.execute(OP_ADD_ADJUSTMENT, expected_revision=1,
                     submission_id=submission, payload=_adjustment_payload("-2"))
        with self.assertRaises(WeekSubmissionReuse):
            self.execute(
                OP_ADD_ADJUSTMENT, expected_revision=1,
                submission_id=submission, payload=_adjustment_payload("-3"),
            )
        self.assertEqual(WorkAdjustment.objects.count(), 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)
        self.assertEqual(self.refresh().revision, 2)
        # A changed payload with a NEW submission id is a fresh valid command.
        self.execute(
            OP_ADD_ADJUSTMENT, expected_revision=2,
            submission_id=uuid.uuid4(), payload=_adjustment_payload("-3"),
        )
        self.assertEqual(self.refresh().effective_hours, Decimal("35"))

    def test_changed_expected_revision_reuse_refused(self):
        submission = uuid.uuid4()
        self.execute(OP_ADD_ADJUSTMENT, expected_revision=1,
                     submission_id=submission, payload=_adjustment_payload("-2"))
        # Same submission id but a different expected revision changes the
        # canonical digest: that is changed reuse, not a replay.
        with self.assertRaises(WeekSubmissionReuse):
            self.execute(OP_ADD_ADJUSTMENT, expected_revision=2,
                         submission_id=submission, payload=_adjustment_payload("-2"))
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)
        self.assertEqual(self.refresh().revision, 2)


# --- domain invariants ----------------------------------------------------------

class OffsettingEntriesTests(WeekChangeTestBase):
    """Offsetting entries with the same total are preserved individually."""

    def test_plus_two_minus_two_keep_two_entries_and_40_hours(self):
        self.execute(OP_ADD_ADJUSTMENT, expected_revision=1,
                     payload=_adjustment_payload("2", category="Extra work",
                                                 note="project surge"))
        self.execute(OP_ADD_ADJUSTMENT, expected_revision=2,
                     payload=_adjustment_payload("-2", category="Vacation",
                                                 note="one day off"))
        week = self.refresh()
        self.assertEqual(week.effective_hours, Decimal("40"))
        self.assertEqual(week.revision, 3)
        # Both adjustments survive with their own date, category, hours, note.
        adjustments = list(WorkAdjustment.objects.order_by("pk"))
        self.assertEqual(len(adjustments), 2)
        self.assertEqual(adjustments[0].hours, Decimal("2"))
        self.assertEqual(adjustments[0].category, "Extra work")
        self.assertEqual(adjustments[1].hours, Decimal("-2"))
        self.assertEqual(adjustments[1].category, "Vacation")
        self.assertEqual(WeekChangeReceipt.objects.count(), 2)
        # Confirming keeps both rows visible in the week's history.
        self.execute(OP_CONFIRM, expected_revision=3)
        self.assertEqual(WorkAdjustment.objects.count(), 2)
        self.assertEqual(self.refresh().effective_hours, Decimal("40"))


class NegativeConfirmRollbackTests(WeekChangeTestBase):
    """A confirm whose optional adjustment drives hours negative rolls back
    everything: no adjustment, no event, no receipt, no revision bump."""

    def test_negative_confirm_rolls_back_all(self):
        with self.assertRaises(WorkWeekServiceError):
            self.execute(
                OP_CONFIRM, expected_revision=1,
                payload={"adjustment": _adjustment_payload("-50")},
            )
        week = self.refresh()
        self.assertEqual(week.revision, 1)
        self.assertEqual(week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertIsNone(week.confirmed_at)
        self.assertEqual(WorkAdjustment.objects.count(), 0)
        self.assertEqual(WorkWeekEvent.objects.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_confirm_with_adjustment_that_stays_positive_applies_once(self):
        result = self.execute(
            OP_CONFIRM, expected_revision=1,
            payload={"adjustment": _adjustment_payload("-2")},
        )
        week = self.refresh()
        self.assertEqual(week.status, WORK_WEEK_CONFIRMED)
        self.assertEqual(week.effective_hours, Decimal("38"))
        self.assertEqual(week.revision, 2)
        self.assertEqual(WorkAdjustment.objects.count(), 1)
        self.assertEqual(WorkWeekEvent.objects.count(), 1)
        self.assertEqual(
            sorted(result.receipt.adjustment_ids + result.receipt.event_ids),
            sorted([result.adjustments[0].pk, result.event.pk]),
        )


class ProhibitedStateTests(WeekChangeTestBase):
    """Prohibited states are refused by the reloaded domain restrictions, and
    the refusal leaves no partial edit and no revision bump."""

    def test_skip_confirmed_week_refused(self):
        self.execute(OP_CONFIRM, expected_revision=1)
        with self.assertRaises(WorkWeekServiceError):
            self.execute(OP_SKIP, expected_revision=2)
        week = self.refresh()
        self.assertEqual(week.status, WORK_WEEK_CONFIRMED)
        self.assertEqual(week.revision, 2)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_reopen_unskipped_week_refused(self):
        with self.assertRaises(WorkWeekServiceError):
            self.execute(OP_REOPEN, expected_revision=1,
                         payload={"reason": "changed my mind"})
        self.assertEqual(self.refresh().revision, 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_adjustment_on_skipped_week_refused(self):
        self.execute(OP_SKIP, expected_revision=1,
                     payload={"reason": "family week"})
        with self.assertRaises(WorkWeekServiceError):
            self.execute(OP_ADD_ADJUSTMENT, expected_revision=2,
                         payload=_adjustment_payload("-2"))
        week = self.refresh()
        self.assertEqual(week.status, WORK_WEEK_SKIPPED)
        self.assertEqual(week.revision, 2)
        self.assertEqual(WorkAdjustment.objects.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_confirm_twice_refused(self):
        self.execute(OP_CONFIRM, expected_revision=1)
        with self.assertRaises(WorkWeekServiceError):
            self.execute(OP_CONFIRM, expected_revision=2)
        self.assertEqual(self.refresh().revision, 2)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_correction_on_invoice_held_week_refused(self):
        # Hold the confirmed week through an invoice allocation (D-6): the
        # ordinary correction path must not touch it.
        self.execute(OP_CONFIRM, expected_revision=1)
        invoice = Invoice.objects.create(client=self.m1_client)
        InvoiceWorkAllocation.objects.create(
            invoice=invoice, work_week=self.week,
            description_snapshot="IT Support Services",
        )
        with self.assertRaises(WorkWeekServiceError):
            self.execute(OP_START_CORRECTION, expected_revision=2,
                         payload={"reason": "want to change hours"})
        week = self.refresh()
        self.assertEqual(week.status, WORK_WEEK_CONFIRMED)
        self.assertEqual(week.revision, 2)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_reviewed_legacy_coverage_blocks_every_operation(self):
        LegacyCoverage.objects.create(
            week=self.week,
            legacy_invoice=LegacyInvoice.objects.create(
                client=self.m1_client, original_id="OLD-1",
                evidence_source="reviewed archive",
            ),
            is_reviewed=True,
        )
        for operation, payload in (
            (OP_ADD_ADJUSTMENT, _adjustment_payload("-2")),
            (OP_CONFIRM, None),
            (OP_SKIP, {"reason": "nope"}),
            (OP_START_CORRECTION, {"reason": "nope"}),
        ):
            with self.assertRaises(WorkWeekServiceError):
                self.execute(operation, expected_revision=1, payload=payload)
        self.assertEqual(self.refresh().revision, 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_unreviewed_coverage_does_not_block(self):
        LegacyCoverage.objects.create(week=self.week, is_reviewed=False,
                                      original_invoice_id="pending-review")
        self.execute(OP_CONFIRM, expected_revision=1)
        self.assertEqual(self.refresh().status, WORK_WEEK_CONFIRMED)

    def test_skip_reopen_round_trip(self):
        skip = self.execute(OP_SKIP, expected_revision=1,
                            payload={"reason": "family week"})
        self.assertEqual(self.refresh().status, WORK_WEEK_SKIPPED)
        reopen = self.execute(OP_REOPEN, expected_revision=2,
                              payload={"reason": "work came back"})
        week = self.refresh()
        self.assertEqual(week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertEqual(week.revision, 3)
        self.assertEqual(skip.receipt.event_ids, [skip.event.pk])
        self.assertEqual(reopen.receipt.event_ids, [reopen.event.pk])

    def test_reopen_and_correction_require_reason(self):
        with self.assertRaises(ValidationError):
            self.execute(OP_REOPEN, expected_revision=1, payload={"reason": ""})
        self.execute(OP_CONFIRM, expected_revision=1)
        with self.assertRaises(ValidationError):
            self.execute(OP_START_CORRECTION, expected_revision=2,
                         payload={"reason": "   "})
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)


class CorrectionReconfirmationTests(WeekChangeTestBase):
    """Confirmed correction and reconfirmation keep every step inspectable:
    the prior confirmation event is preserved, the correction start carries
    the reason, and the receipts link the created events."""

    def test_correct_then_reconfirm_preserves_evidence(self):
        first_confirm = self.execute(OP_CONFIRM, expected_revision=1)
        correction = self.execute(
            OP_START_CORRECTION, expected_revision=2,
            payload={"reason": "Tuesday was 6 hours, not 8"},
        )
        self.execute(OP_ADD_ADJUSTMENT, expected_revision=3,
                     payload=_adjustment_payload("-2", category="Correction",
                                                 note="Tuesday actual 6h"))
        reconfirm = self.execute(OP_CONFIRM, expected_revision=4)

        week = self.refresh()
        self.assertEqual(week.status, WORK_WEEK_CONFIRMED)
        self.assertEqual(week.effective_hours, Decimal("38"))
        self.assertEqual(week.revision, 5)

        events = list(WorkWeekEvent.objects.order_by("pk"))
        self.assertEqual([e.action for e in events],
                         ["confirm", "correction_start", "confirm"])
        # The original confirmation event is untouched (immutable history).
        self.assertEqual(events[0].pk, first_confirm.event.pk)
        self.assertEqual(events[0].old_effective_hours, Decimal("40"))
        self.assertEqual(events[0].new_effective_hours, Decimal("40"))
        self.assertEqual(events[1].pk, correction.event.pk)
        self.assertEqual(events[1].reason, "Tuesday was 6 hours, not 8")
        self.assertEqual(events[1].old_status, WORK_WEEK_CONFIRMED)
        self.assertEqual(events[1].new_status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertEqual(events[2].pk, reconfirm.event.pk)
        self.assertEqual(events[2].old_effective_hours, Decimal("38"))

        receipts = list(WeekChangeReceipt.objects.order_by("pk"))
        self.assertEqual(len(receipts), 4)
        self.assertEqual([r.operation for r in receipts],
                         ["confirm", "start_correction", "add_adjustment",
                          "confirm"])
        self.assertEqual(receipts[1].reason, "Tuesday was 6 hours, not 8")
        self.assertEqual(receipts[1].old_status, WORK_WEEK_CONFIRMED)
        self.assertEqual(receipts[1].new_status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertEqual(receipts[1].old_revision, 2)
        self.assertEqual(receipts[1].new_revision, 3)
        self.assertEqual(receipts[3].event_ids, [events[2].pk])
        self.assertEqual(receipts[3].old_effective_hours, Decimal("38"))
        self.assertEqual(receipts[3].new_effective_hours, Decimal("38"))

    def test_replaying_the_correction_submission_returns_original_event(self):
        self.execute(OP_CONFIRM, expected_revision=1)
        submission = uuid.uuid4()
        payload = {"reason": "typo in Tuesday"}
        correction = self.execute(OP_START_CORRECTION, expected_revision=2,
                                  submission_id=submission, payload=payload)
        replay = self.execute(OP_START_CORRECTION, expected_revision=2,
                              submission_id=submission, payload=payload)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.event.pk, correction.event.pk)
        self.assertEqual(self.refresh().revision, 3)
        self.assertEqual(WeekChangeReceipt.objects.count(), 2)


# --- attribution and authorization ----------------------------------------------

class SeparateUserTests(WeekChangeTestBase):
    """Two real accounts each act with their own attribution; a submission id
    belongs to the principal that used it."""

    def setUp(self):
        super().setUp()
        self.second = User.objects.create_user(username="backup-owner",
                                               password=OWNER_PASSWORD)

    def test_each_actor_recorded_on_own_receipt(self):
        first = self.execute(OP_ADD_ADJUSTMENT, expected_revision=1,
                             user=self.owner, payload=_adjustment_payload("-2"))
        second = self.execute(OP_CONFIRM, expected_revision=2, user=self.second)
        self.assertEqual(first.receipt.actor_user_id, self.owner.pk)
        self.assertEqual(first.receipt.actor_username, "owner")
        self.assertEqual(second.receipt.actor_user_id, self.second.pk)
        self.assertEqual(second.receipt.actor_username, "backup-owner")
        self.assertEqual(second.event.actor, "backup-owner")
        week = self.refresh()
        self.assertEqual((week.revision, week.status), (3, WORK_WEEK_CONFIRMED))

    def test_cross_principal_replay_refused(self):
        submission = uuid.uuid4()
        self.execute(OP_ADD_ADJUSTMENT, expected_revision=1, user=self.owner,
                     submission_id=submission, payload=_adjustment_payload("-2"))
        with self.assertRaises(WeekSubmissionReuse):
            self.execute(OP_ADD_ADJUSTMENT, expected_revision=1,
                         user=self.second, submission_id=submission,
                         payload=_adjustment_payload("-2"))
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)
        self.assertEqual(self.refresh().revision, 2)

    def test_own_replay_allowed(self):
        submission = uuid.uuid4()
        payload = {"reason": "family week"}
        self.execute(OP_SKIP, expected_revision=1, user=self.second,
                     submission_id=submission, payload=payload)
        replay = self.execute(OP_SKIP, expected_revision=1, user=self.second,
                              submission_id=submission, payload=payload)
        self.assertTrue(replay.replayed)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)


class UnauthenticatedActorTests(WeekChangeTestBase):
    """Authorization is enforced at the action boundary: an unauthenticated
    or deactivated actor is rejected before any write."""

    def test_anonymous_rejected(self):
        with self.assertRaises(WeekAuthorizationError):
            self.execute(OP_ADD_ADJUSTMENT, expected_revision=1,
                         user=AnonymousUser(), payload=_adjustment_payload("-2"))
        self.assertEqual(self.refresh().revision, 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_none_rejected(self):
        # Call the entry point directly: the helper would substitute a
        # default actor, and None must stay None at the boundary.
        with self.assertRaises(WeekAuthorizationError):
            execute_week_change(
                week_id=self.week.pk, expected_revision=1, user=None,
                submission_id=uuid.uuid4(), operation=OP_CONFIRM,
            )
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)
        self.assertEqual(self.refresh().revision, 1)

    def test_deactivated_account_rejected(self):
        ghost = User.objects.create_user(username="ghost",
                                         password=OWNER_PASSWORD)
        ghost.is_active = False
        ghost.save()
        with self.assertRaises(WeekAuthorizationError):
            self.execute(OP_CONFIRM, expected_revision=1, user=ghost)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_no_authority_by_flag_or_username_guess(self):
        # Flags are not grants (PERMISSIONS.md): a staff/superuser flag on a
        # logged-out request never authorizes anything, and the entry point
        # takes only the authenticated user object — not a username string.
        with self.assertRaises(WeekAuthorizationError):
            self.execute(OP_CONFIRM, expected_revision=1, user="owner")


# --- receipt audit content and append-only guards ---------------------------------

class ReceiptAuditTests(WeekChangeTestBase):
    """The receipt keeps the stable actor id and username, source, login
    reference and label, timestamp, action, reason, old/new state, hours,
    revisions and links."""

    def test_receipt_records_full_audit_context(self):
        login_ref = uuid.uuid4()
        submission = uuid.uuid4()
        result = self.execute(
            OP_SKIP, expected_revision=1, submission_id=submission,
            payload={"reason": "family week"},
            login_reference=login_ref,
            browser_label="Work laptop",
            source="service",
        )
        receipt = result.receipt
        self.assertEqual(receipt.submission_id, submission)
        self.assertEqual(receipt.actor_user_id, self.owner.pk)
        self.assertEqual(receipt.actor_username, "owner")
        self.assertEqual(receipt.source, "service")
        self.assertEqual(receipt.login_reference, str(login_ref))
        self.assertEqual(receipt.browser_label, "Work laptop")
        self.assertIsNotNone(receipt.created_at)
        self.assertEqual(receipt.operation, "skip")
        self.assertEqual(receipt.reason, "family week")
        self.assertEqual(receipt.old_status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertEqual(receipt.new_status, WORK_WEEK_SKIPPED)
        self.assertEqual(receipt.old_effective_hours, Decimal("40"))
        self.assertEqual(receipt.new_effective_hours, Decimal("40"))
        self.assertEqual((receipt.old_revision, receipt.new_revision), (1, 2))
        self.assertRegex(receipt.payload_digest, r"^[0-9a-f]{64}$")
        self.assertEqual(receipt.adjustment_ids, [])
        self.assertEqual(receipt.event_ids, [result.event.pk])

    def test_login_reference_must_be_uuid_never_session_text(self):
        with self.assertRaises(ValidationError):
            self.execute(OP_CONFIRM, expected_revision=1,
                         login_reference="session-abc123-csrf")
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)
        # A UUID passed as a plain string is accepted and canonicalized.
        result = self.execute(OP_CONFIRM, expected_revision=1,
                              login_reference=str(uuid.uuid4()))
        self.assertEqual(len(result.receipt.login_reference), 36)

    def test_browser_label_context_only(self):
        result = self.execute(OP_CONFIRM, expected_revision=1,
                              browser_label="Home desktop")
        self.assertEqual(result.receipt.browser_label, "Home desktop")
        with self.assertRaises(ValidationError):
            self.execute(OP_SKIP, expected_revision=1,
                         browser_label="x" * 200)
        with self.assertRaises(ValidationError):
            self.execute(OP_SKIP, expected_revision=1,
                         browser_label="tab\nseparated")

    def test_receipt_immutable_through_model_save(self):
        result = self.execute(OP_CONFIRM, expected_revision=1)
        receipt = result.receipt
        receipt.reason = "rewritten after the fact"
        with self.assertRaises(WeekChangeReceiptImmutableError):
            receipt.save()
        receipt.refresh_from_db()
        self.assertEqual(receipt.reason, "")

    def test_receipt_cannot_be_deleted(self):
        result = self.execute(OP_CONFIRM, expected_revision=1)
        with self.assertRaises(WeekChangeReceiptImmutableError):
            result.receipt.delete()
        # Bulk querysets also cannot erase receipts (pre_delete guard). The
        # bulk-delete attempt marks its own inner transaction for rollback,
        # so it runs inside a savepoint to keep the test transaction usable.
        with self.assertRaises(WeekChangeReceiptImmutableError):
            with transaction.atomic():
                WeekChangeReceipt.objects.all().delete()
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_database_triggers_block_raw_update_and_delete(self):
        result = self.execute(OP_CONFIRM, expected_revision=1)
        cursor = connections["default"].cursor()
        # RAISE(ABORT) reports as an integrity failure; a locking refusal is
        # an operational one. Either way the raw write must not go through.
        with self.assertRaises((IntegrityError, OperationalError)):
            with transaction.atomic():
                cursor.execute(
                    "UPDATE core_week_change_receipt SET reason = %s "
                    "WHERE id = %s",
                    ["silently rewritten", result.receipt.pk],
                )
        with self.assertRaises((IntegrityError, OperationalError)):
            with transaction.atomic():
                cursor.execute(
                    "DELETE FROM core_week_change_receipt WHERE id = %s",
                    [result.receipt.pk],
                )
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_one_revision_per_receipt_enforced_by_database(self):
        result = self.execute(OP_CONFIRM, expected_revision=1)
        cursor = connections["default"].cursor()
        cursor.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' "
            "AND name='core_week_change_receipt'"
        )
        table_sql = cursor.fetchone()[0]
        self.assertIn("week_change_receipt_one_step", table_sql)


# --- command validation -----------------------------------------------------------

class CommandValidationTests(WeekChangeTestBase):
    """Malformed commands are refused before any write, with no partial
    effect."""

    def _expect_rejected(self, coro_payload_kwargs):
        with self.assertRaises(ValidationError):
            self.execute(**coro_payload_kwargs)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)
        self.assertEqual(self.refresh().revision, 1)

    def test_unknown_operation(self):
        self._expect_rejected({"operation": "delete_week",
                               "expected_revision": 1})

    def test_unknown_payload_field(self):
        payload = _adjustment_payload("-2")
        payload["hours_but_really_minutes"] = 120
        self._expect_rejected({"operation": OP_ADD_ADJUSTMENT,
                               "expected_revision": 1, "payload": payload})

    def test_float_hours_rejected(self):
        payload = _adjustment_payload("-2")
        payload["hours"] = -2.5  # binary float
        self._expect_rejected({"operation": OP_ADD_ADJUSTMENT,
                               "expected_revision": 1, "payload": payload})

    def test_overprecise_hours_rejected(self):
        payload = _adjustment_payload(Decimal("-2.005"))
        self._expect_rejected({"operation": OP_ADD_ADJUSTMENT,
                               "expected_revision": 1, "payload": payload})

    def test_bad_date_rejected(self):
        payload = _adjustment_payload("-2")
        payload["service_date"] = "not-a-date"
        self._expect_rejected({"operation": OP_ADD_ADJUSTMENT,
                               "expected_revision": 1, "payload": payload})

    def test_adjustment_date_outside_week_refused_by_domain(self):
        payload = _adjustment_payload("-2", service_date=datetime.date(2026, 11, 30))
        with self.assertRaises(WorkWeekServiceError):
            self.execute(OP_ADD_ADJUSTMENT, expected_revision=1, payload=payload)
        self.assertEqual(self.refresh().revision, 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_bad_submission_id_rejected(self):
        with self.assertRaises(ValidationError):
            self.execute(OP_CONFIRM, expected_revision=1,
                         submission_id="not-a-uuid")

    def test_bad_expected_revision_rejected(self):
        for bad in (0, -1, "x", None, True):
            with self.assertRaises(ValidationError):
                self.execute(OP_CONFIRM, expected_revision=bad)

    def test_missing_week_rejected(self):
        with self.assertRaises(ValidationError):
            execute_week_change(
                week_id=999999, expected_revision=1, user=self.owner,
                submission_id=uuid.uuid4(), operation=OP_CONFIRM,
            )
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_revision_zero_blocked_by_database_constraint(self):
        cursor = connections["default"].cursor()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                cursor.execute(
                    "UPDATE core_workweek SET revision = 0 WHERE id = %s",
                    [self.week.pk],
                )
        self.assertEqual(self.refresh().revision, 1)

    def test_digest_is_canonical(self):
        canonical_a = {"reason": "family week"}
        canonical_b = {"reason": "family week"}
        d1 = payload_digest(7, 1, "skip", canonical_a)
        d2 = payload_digest(7, 1, "skip", canonical_b)
        d3 = payload_digest(7, 2, "skip", canonical_a)
        d4 = payload_digest(8, 1, "skip", canonical_a)
        self.assertEqual(d1, d2)
        self.assertNotEqual(d1, d3)
        self.assertNotEqual(d1, d4)


class NoFabricatedAttributionTests(WeekChangeTestBase):
    """Historic adjustments made through the legacy service path keep their
    original facts; no receipt or author is invented for them."""

    def test_legacy_adjustment_stays_unattributed(self):
        legacy = add_adjustment(self.week, TUESDAY, "Vacation",
                                Decimal("-8"), "before M10")
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)
        # A later command through the entry point records only its own rows.
        result = self.execute(
            OP_ADD_ADJUSTMENT, expected_revision=1,
            payload=_adjustment_payload("-2"),
        )
        self.assertEqual(result.receipt.adjustment_ids,
                         [result.adjustments[0].pk])
        legacy.refresh_from_db()
        self.assertEqual(legacy.hours, Decimal("-8"))
        self.assertEqual(legacy.category, "Vacation")
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)
        # The legacy adjustment is still part of the week's history.
        self.assertEqual(self.refresh().effective_hours, Decimal("30"))


# --- concurrent writers on one file-backed database (Codex checkpoint aid) --------

class ConcurrentClaimTests(TransactionTestCase):
    """Two real threads, two real connections, one SQLite file.

    Both tabs saw 40/rev1. Both submit a −2 change expecting rev1 with
    different submission ids. Exactly one may advance the week to 38/rev2;
    the other must return the distinct conflict (stale claim or a refused
    stale write transaction), and the loser must not leave a partial edit.

    Runs only against a file-backed WAL test database (DJANGO_TEST_DB set);
    an in-memory database cannot be shared between connections, and a skip
    is not evidence about concurrency.

    The committed receipts collide with the append-only delete trigger during
    the normal TransactionTestCase teardown flush. Following the ledger race
    tests (core.tests_m4_004_correction_race), the teardown drops the two
    receipt guards, flushes, and re-arms exactly the trigger definitions the
    migration installed, read back from sqlite_master, asserting they were
    present before the drop and identical after the restore. Test-only
    cleanup of the test database; the boundary stays armed for every other
    test class in the run.
    """

    GUARDED_TABLES = ("core_week_change_receipt",)
    EXPECTED_GUARD_TRIGGERS = (
        "core_week_change_receipt_no_update",
        "core_week_change_receipt_no_delete",
    )

    def _guard_rows(self, cursor):
        placeholders = ", ".join(["%s"] * len(self.GUARDED_TABLES))
        cursor.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' "
            f"AND tbl_name IN ({placeholders}) ORDER BY name",
            list(self.GUARDED_TABLES),
        )
        return cursor.fetchall()

    def _fixture_teardown(self):
        cursor = connections["default"].cursor()
        guards = self._guard_rows(cursor)
        names = {name for name, _sql in guards}
        self.assertTrue(guards, "no week-change receipt guards exist to restore")
        self.assertEqual(
            set(self.EXPECTED_GUARD_TRIGGERS) - names, set(),
            "the week-change receipt append-only guards are missing from the "
            "test database",
        )
        for name, _sql in guards:
            cursor.execute(f"DROP TRIGGER IF EXISTS {name};")
        try:
            super()._fixture_teardown()
        finally:
            cursor = connections["default"].cursor()
            for _name, sql in guards:
                cursor.execute(sql)
            restored = self._guard_rows(cursor)
            self.assertEqual(
                {(name, sql) for name, sql in restored},
                {(name, sql) for name, sql in guards},
                "the week-change receipt guards were not re-armed exactly as "
                "the migration armed them",
            )

    def setUp(self):
        cursor = connections["default"].cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        self.test_database = str(connections["default"].settings_dict["NAME"])
        self.test_journal_mode = cursor.fetchone()[0]
        self.business, self.m1_client, self.service, self.engagement = _make_base()
        self.owner = User.objects.create_user(username="owner",
                                              password=OWNER_PASSWORD)
        self.week = _make_week(self.engagement)

    def _require_wal_file_database(self):
        if self.test_journal_mode != "wal" or not os.path.isfile(self.test_database):
            self.skipTest(
                "competing writers need one real SQLite file; this run's test "
                f"database is {self.test_database!r} reporting journal_mode="
                f"{self.test_journal_mode!r}. Run with DJANGO_TEST_DB set to an "
                "isolated SQLite file to execute it. A skip is not evidence "
                "about concurrency."
            )

    def test_stale_tab_conflicts_after_competing_commit(self):
        self._require_wal_file_database()
        barrier = threading.Barrier(2, timeout=15)
        outcomes, evidence = {}, {}

        def run(label):
            try:
                arrived = barrier.wait(timeout=15)
                conn = connections["default"]
                evidence[label] = {
                    "connection_id": id(conn),
                    "own_thread_connection":
                        conn._thread_ident == threading.get_ident(),
                    "database": str(conn.settings_dict["NAME"]),
                    "journal_mode":
                        conn.cursor().execute("PRAGMA journal_mode")
                        .fetchone()[0],
                }
                outcomes[label] = ("ok", execute_week_change(
                    week_id=self.week.pk,
                    expected_revision=1,
                    user=self.owner,
                    submission_id=uuid.uuid4(),
                    operation=OP_ADD_ADJUSTMENT,
                    payload=_adjustment_payload("-2",
                                                category=f"Tab {label}"),
                ))
            except BaseException as exc:  # recorded for the assertions below
                outcomes[label] = ("refused", exc)
            finally:
                connections["default"].close()

        threads = [threading.Thread(target=run, args=(label,), name=label)
                   for label in ("left", "right")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        self.assertFalse(any(t.is_alive() for t in threads), "a writer hung")
        self.assertEqual(len(outcomes), 2)
        for label in ("left", "right"):
            self.assertNotIsInstance(
                outcomes[label][1], threading.BrokenBarrierError,
                f"the {label} writer never reached the rendezvous: "
                f"{outcomes[label][1]!r}",
            )
        rows = list(evidence.values())
        self.assertEqual(len(rows), 2, rows)
        self.assertTrue(all(row["own_thread_connection"] for row in rows), rows)
        self.assertEqual(len({row["connection_id"] for row in rows}), 2, rows)
        self.assertEqual(len({row["database"] for row in rows}), 1, rows)
        self.assertNotIn(":memory:", {row["database"] for row in rows})
        self.assertEqual({row["journal_mode"] for row in rows}, {"wal"}, rows)

        accepted = [label for label, (kind, _) in outcomes.items()
                    if kind == "ok"]
        refused = [label for label, (kind, _) in outcomes.items()
                   if kind == "refused"]
        self.assertEqual(len(accepted), 1,
                         f"exactly one writer may be accepted: {outcomes}")
        self.assertEqual(len(refused), 1, outcomes)
        loser_exc = outcomes[refused[0]][1]
        self.assertIsInstance(
            loser_exc, WeekChangeConflict,
            f"the stale writer must return the distinct conflict, got "
            f"{type(loser_exc).__name__}: {loser_exc!r}",
        )

        week = WorkWeek.objects.get(pk=self.week.pk)
        self.assertEqual(week.revision, 2)
        self.assertEqual(week.effective_hours, Decimal("38"))
        self.assertEqual(WorkAdjustment.objects.count(), 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)
        receipt = WeekChangeReceipt.objects.first()
        self.assertEqual(receipt.old_revision, 1)
        self.assertEqual(receipt.new_revision, 2)
