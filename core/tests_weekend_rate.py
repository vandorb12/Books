"""M10-004A — weekend rate storage and date selection ONLY.

Controlling documents: M10_004_TICKET.md "Optional weekend rate",
DEC-WORK-RATE-004 and DEC-WORK-RATE-005 (LOCKED 2026-12-15), DEC-RATE-002,
AGENTS.md minor-units guardrail and rule 5 (no silent overwrite).

Model layer only: the nullable per-version Saturday/Sunday amount in integer
cents, its positivity at model and database level, its immutability like the
regular amount, and EffectiveRate.hourly_cents_on(service_date) for an
already-selected version. No entry UI, invoice, preview, allocation or export
integration in this slice. Synthetic data only.
"""

import datetime as dt

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from .models import Client, EffectiveRate, Engagement, Service

# The ticket's synthetic week: Monday 2026-03-30 through Sunday 2026-04-05,
# with the following Monday 2026-04-06 back at regular pricing.
MON = dt.date(2026, 3, 30)
TUE = dt.date(2026, 3, 31)
WED = dt.date(2026, 4, 1)
THU = dt.date(2026, 4, 2)
FRI = dt.date(2026, 4, 3)
SAT = dt.date(2026, 4, 4)
SUN = dt.date(2026, 4, 5)
NEXT_MON = dt.date(2026, 4, 6)
WEEK = [MON, TUE, WED, THU, FRI, SAT, SUN]


def _engagement(label):
    service, _ = Service.objects.get_or_create(name="IT Support Services")
    return Engagement.objects.create(
        client=Client.objects.create(name=f"Weekend Rate {label}"),
        service=service,
        description=f"Weekend rate synthetic {label}",
    )


class WeekendSelectionTest(TestCase):
    """hourly_cents_on() on an already-selected version (DEC-WORK-RATE-005)."""

    def setUp(self):
        self.engagement = _engagement("selection")

    def _rate(self, hourly_cents, weekend_hourly_cents=None, effective_from=MON):
        return EffectiveRate.objects.create(
            engagement=self.engagement,
            effective_from=effective_from,
            hourly_cents=hourly_cents,
            weekend_hourly_cents=weekend_hourly_cents,
        )

    def test_blank_override_bills_every_day_at_the_regular_amount(self):
        rate = self._rate(10000)
        self.assertIsNone(rate.weekend_hourly_cents)
        for day in WEEK:
            self.assertEqual(rate.hourly_cents_on(day), 10000)

    def test_weekdays_keep_regular_pricing_when_an_override_is_set(self):
        rate = self._rate(10000, 15000)
        for day in (MON, TUE, WED, THU, FRI):
            self.assertEqual(rate.hourly_cents_on(day), 10000)

    def test_saturday_and_sunday_use_the_override(self):
        rate = self._rate(10000, 15000)
        self.assertEqual(rate.hourly_cents_on(SAT), 15000)
        self.assertEqual(rate.hourly_cents_on(SUN), 15000)

    def test_following_monday_returns_to_regular_pricing(self):
        rate = self._rate(10000, 15000)
        self.assertEqual(rate.hourly_cents_on(NEXT_MON), 10000)

    def test_no_multiplier_when_override_matches_the_regular_amount(self):
        # DEC-WORK-RATE-005: the weekend amount is a fixed pair, never a
        # computed multiplier. A pair stored equal bills equal on both sides.
        rate = self._rate(10000, 10000)
        self.assertEqual(rate.hourly_cents_on(SAT), 10000)
        self.assertEqual(rate.hourly_cents_on(MON), 10000)

    def test_missing_service_date_returns_none_explicitly(self):
        # DEC-WORK-RATE-004: undated work needs explicit allocation; the
        # version must not guess a day category.
        self.assertIsNone(self._rate(10000).hourly_cents_on(None))
        self.assertIsNone(
            self._rate(10000, 15000, effective_from=TUE).hourly_cents_on(None)
        )

    def test_selection_is_integer_cents_not_float(self):
        rate = self._rate(10000, 15000)
        for day, expected in ((FRI, 10000), (SAT, 15000)):
            amount = rate.hourly_cents_on(day)
            self.assertIsInstance(amount, int)
            self.assertEqual(amount, expected)


class WeekendRateConstraintTest(TestCase):
    """Blank is allowed; a set override must be positive at model and DB level."""

    def setUp(self):
        self.engagement = _engagement("constraints")

    def _unsaved(self, weekend_hourly_cents):
        return EffectiveRate(
            engagement=self.engagement,
            effective_from=MON,
            hourly_cents=10000,
            weekend_hourly_cents=weekend_hourly_cents,
        )

    def test_blank_override_is_allowed_and_stored_as_null(self):
        rate = EffectiveRate.objects.create(
            engagement=self.engagement, effective_from=MON, hourly_cents=10000
        )
        rate.refresh_from_db()
        self.assertIsNone(rate.weekend_hourly_cents)
        rate.full_clean()  # blank passes model validation too

    def test_zero_override_rejected_by_model_validation(self):
        with self.assertRaises(ValidationError) as cm:
            self._unsaved(0).full_clean()
        self.assertIn("weekend_hourly_cents", cm.exception.error_dict)

    def test_negative_override_rejected_by_model_validation(self):
        with self.assertRaises(ValidationError) as cm:
            self._unsaved(-15000).full_clean()
        self.assertIn("weekend_hourly_cents", cm.exception.error_dict)

    def test_database_check_rejects_zero_even_bypassing_model_validation(self):
        # objects.create() skips full_clean, so this hits the stored check.
        with transaction.atomic():
            with self.assertRaises(IntegrityError):
                EffectiveRate.objects.create(
                    engagement=self.engagement,
                    effective_from=MON,
                    hourly_cents=10000,
                    weekend_hourly_cents=0,
                )

    def test_database_check_rejects_negative_even_bypassing_model_validation(self):
        with transaction.atomic():
            with self.assertRaises(IntegrityError):
                EffectiveRate.objects.create(
                    engagement=self.engagement,
                    effective_from=MON,
                    hourly_cents=10000,
                    weekend_hourly_cents=-1,
                )

    def test_weekend_column_is_integer_cents_not_float(self):
        field = EffectiveRate._meta.get_field("weekend_hourly_cents")
        self.assertEqual(field.get_internal_type(), "PositiveBigIntegerField")
        self.assertTrue(field.null)
        self.assertTrue(field.blank)
        self.assertFalse(field.has_default())


class WeekendRateImmutabilityTest(TestCase):
    """Both amounts on a saved version are protected from in-place edits."""

    def setUp(self):
        self.engagement = _engagement("immutability")
        self.rate = EffectiveRate.objects.create(
            engagement=self.engagement,
            effective_from=MON,
            hourly_cents=10000,
            weekend_hourly_cents=15000,
        )

    def test_override_cannot_be_repriced_in_place(self):
        self.rate.weekend_hourly_cents = 16000
        with self.assertRaises(ValidationError):
            self.rate.save()
        self.rate.refresh_from_db()
        self.assertEqual(self.rate.weekend_hourly_cents, 15000)

    def test_override_cannot_be_stripped_to_blank_in_place(self):
        self.rate.weekend_hourly_cents = None
        with self.assertRaises(ValidationError):
            self.rate.save()
        self.rate.refresh_from_db()
        self.assertEqual(self.rate.weekend_hourly_cents, 15000)

    def test_blank_override_cannot_be_added_in_place(self):
        blank = EffectiveRate.objects.create(
            engagement=self.engagement, effective_from=TUE, hourly_cents=10000
        )
        blank.weekend_hourly_cents = 15000
        with self.assertRaises(ValidationError):
            blank.save()
        blank.refresh_from_db()
        self.assertIsNone(blank.weekend_hourly_cents)

    def test_regular_amount_still_protected_after_the_weekend_field_exists(self):
        self.rate.hourly_cents = 9999
        with self.assertRaises(ValidationError):
            self.rate.save()
        self.rate.refresh_from_db()
        self.assertEqual(self.rate.hourly_cents, 10000)
        self.assertEqual(self.rate.weekend_hourly_cents, 15000)


class WeekendRateHistoryTest(TestCase):
    """Corrections append replacements; every stored pair stays selectable and frozen."""

    def setUp(self):
        self.engagement = _engagement("history")

    def _correct(self, original, **changes):
        """Model-level replacement append, as the accepted correction flow stores it."""
        original.is_current = False
        original.save()
        facts = {
            "engagement": original.engagement,
            "effective_from": original.effective_from,
            "hourly_cents": original.hourly_cents,
            "weekend_hourly_cents": original.weekend_hourly_cents,
        }
        facts.update(changes)
        return EffectiveRate.objects.create(
            supersedes=original, correction_reason=facts.pop("reason", "Synthetic correction"),
            **facts,
        )

    def test_replacement_carries_its_own_pair_and_the_original_stays_frozen(self):
        original = EffectiveRate.objects.create(
            engagement=self.engagement,
            effective_from=MON,
            hourly_cents=10000,
            weekend_hourly_cents=15000,
        )
        replacement = self._correct(
            original,
            effective_from=dt.date(2026, 4, 1),
            hourly_cents=11000,
            weekend_hourly_cents=16000,
            reason="Weekend coverage rate raised",
        )
        original.refresh_from_db()
        self.assertFalse(original.is_current)
        self.assertEqual((original.hourly_cents, original.weekend_hourly_cents), (10000, 15000))
        self.assertTrue(replacement.is_current)
        # The frozen original pair remains selectable for its own service dates.
        self.assertEqual(original.hourly_cents_on(SAT), 15000)
        self.assertEqual(original.hourly_cents_on(MON), 10000)
        # The replacement pair applies from its own effective date onward.
        self.assertEqual(replacement.hourly_cents_on(SUN), 16000)
        self.assertEqual(replacement.hourly_cents_on(NEXT_MON), 11000)
        # A superseded version cannot be edited after the replacement exists.
        original.weekend_hourly_cents = 17000
        with self.assertRaises(ValidationError):
            original.save()

    def test_replacement_can_introduce_an_override_from_a_blank_original(self):
        original = EffectiveRate.objects.create(
            engagement=self.engagement, effective_from=MON, hourly_cents=10000
        )
        replacement = self._correct(original, weekend_hourly_cents=15000)
        original.refresh_from_db()
        self.assertIsNone(original.weekend_hourly_cents)
        self.assertEqual(original.hourly_cents_on(SAT), 10000)  # blank = regular
        self.assertEqual(replacement.hourly_cents_on(SAT), 15000)

    def test_replacement_can_retire_an_override_without_touching_history(self):
        original = EffectiveRate.objects.create(
            engagement=self.engagement,
            effective_from=MON,
            hourly_cents=10000,
            weekend_hourly_cents=15000,
        )
        replacement = self._correct(original, weekend_hourly_cents=None)
        original.refresh_from_db()
        self.assertEqual(original.weekend_hourly_cents, 15000)
        self.assertEqual(original.hourly_cents_on(SUN), 15000)
        self.assertIsNone(replacement.weekend_hourly_cents)
        self.assertEqual(replacement.hourly_cents_on(SUN), 10000)  # blank = regular

    def test_second_replacement_extends_the_chain_without_editing_prior_pairs(self):
        original = EffectiveRate.objects.create(
            engagement=self.engagement,
            effective_from=MON,
            hourly_cents=10000,
            weekend_hourly_cents=15000,
        )
        middle = self._correct(original, hourly_cents=11000)
        latest = self._correct(middle, weekend_hourly_cents=18000, reason="Clarification")
        self.assertEqual(
            [(r.hourly_cents, r.weekend_hourly_cents) for r in (original, middle, latest)],
            [(10000, 15000), (11000, 15000), (11000, 18000)],
        )
        self.assertEqual(latest.hourly_cents_on(SAT), 18000)
        self.assertEqual(latest.hourly_cents_on(FRI), 11000)
        self.assertEqual(EffectiveRate.objects.filter(is_current=True).count(), 1)


class WeekendRateMigrationShapeTest(TestCase):
    """The migration only widens the rate table: no backfill, no inference."""

    def test_migration_0064_adds_only_the_nullable_column_and_the_check(self):
        import importlib

        migration = importlib.import_module("core.migrations.0064_weekend_rate").Migration
        self.assertEqual(migration.dependencies, [("core", "0063_m10_003_invoice_week_audit")])
        self.assertEqual(
            [type(op).__name__ for op in migration.operations],
            ["AddField", "AddConstraint"],
        )
        add_field, add_constraint = migration.operations
        self.assertEqual(add_field.model_name, "effectiverate")
        self.assertEqual(add_field.name, "weekend_hourly_cents")
        self.assertTrue(add_field.field.null)
        self.assertTrue(add_field.field.blank)
        self.assertFalse(add_field.field.has_default())
        self.assertEqual(add_constraint.model_name, "effectiverate")
        self.assertEqual(
            add_constraint.constraint.name, "effective_rate_weekend_amount_positive_when_set"
        )
