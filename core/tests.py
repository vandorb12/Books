"""M1 acceptance tests (synthetic data only — no real financial records).

Covers M1_TICKET.md acceptance examples A1–A9:
auth, create/edit/reload per record, history survives configuration changes,
append-only rates, integer-cents money guardrail, seeded categories, boundary.
"""

import datetime
import os
from contextlib import contextmanager
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from django.urls import NoReverseMatch, reverse

from .forms import BusinessForm
from .views import THROTTLE_KEY


@contextmanager
def with_env(**updates):
    """Temporarily set (or clear, with value None) environment variables."""
    old = {k: os.environ.get(k) for k in updates}
    for key, value in updates.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    try:
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

from .models import (
    Business,
    Client,
    EffectiveRate,
    Engagement,
    ExpenseCategory,
    FinancialAccount,
    PaymentSource,
    Service,
)

User = get_user_model()

OWNER_PASSWORD = "correct-horse-battery-staple-99"


def make_owner(username="owner"):
    return User.objects.create_user(username=username, password=OWNER_PASSWORD)


class AuthTest(TestCase):
    """A1: anonymous redirect, login, no public signup. Throttling."""

    def test_anonymous_redirected_to_login(self):
        response = self.client.get(reverse("home"))
        self.assertRedirects(response, f"{reverse('login')}?next=/")

    def test_login_page_renders_without_signup(self):
        response = self.client.get(reverse("login"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Owner account only")
        self.assertNotContains(response, '<nav>')
        self.assertNotContains(response, 'href="/clients/"')

    def test_no_signup_url_exists(self):
        with self.assertRaises(NoReverseMatch):
            reverse("signup")
        with self.assertRaises(NoReverseMatch):
            reverse("password_reset")

    def test_login_and_home(self):
        make_owner()
        self.assertTrue(self.client.login(username="owner", password=OWNER_PASSWORD))
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Overview")
        self.assertContains(response, 'href="/clients/"')

    def test_login_throttled_after_repeated_failures(self):
        make_owner()
        for _ in range(5):
            response = self.client.post(
                reverse("login"), {"username": "owner", "password": "wrong-password-000"}
            )
        self.assertEqual(response.status_code, 200)
        # 6th attempt is blocked even with correct credentials.
        response = self.client.post(
            reverse("login"), {"username": "owner", "password": OWNER_PASSWORD}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Too many failed attempts")

    def tearDown(self):
        # The failed-attempt counter and its blocked flag stay in the shared
        # local cache for THROTTLE_WINDOW. Clear what this test recorded so a
        # later sign-in through the same login view, in the same test process,
        # is not refused: the runner reaches the modules that sign in as
        # "owner" seconds after this one, well inside the block window.
        for username in ("owner",):
            key = THROTTLE_KEY.format(ip="127.0.0.1", username=username)
            cache.delete(key)
            cache.delete(f"{key}:blocked")


class BusinessSettingsTest(TestCase):
    """A2: create/edit/reload business settings with M0 defaults."""

    def setUp(self):
        make_owner()
        self.client.login(username="owner", password=OWNER_PASSWORD)

    def test_defaults_net15_friday_evening_usd(self):
        business = Business.objects.create(name="Sample IT")
        self.assertEqual(business.default_payment_term, "net_15")
        self.assertEqual(business.confirmation_weekday, "fri")
        self.assertEqual(business.confirmation_time, datetime.time(18, 0))
        self.assertEqual(business.currency, "USD")

    def test_edit_and_reload(self):
        business = Business.objects.create(name="Sample IT")
        response = self.client.post(
            reverse("business_settings"),
            {
                "name": "Sample IT Consulting",
                "currency": "USD",
                "default_payment_term": "net_30",
                "late_payment_wording": "Late payment may be discussed.",
                "confirmation_weekday": "thu",
                "confirmation_time": "17:30",
            },
        )
        self.assertRedirects(response, reverse("home"))
        business.refresh_from_db()
        self.assertEqual(business.name, "Sample IT Consulting")
        self.assertEqual(business.default_payment_term, "net_30")
        self.assertEqual(business.late_payment_wording, "Late payment may be discussed.")
        self.assertEqual(business.confirmation_weekday, "thu")
        self.assertEqual(business.confirmation_time, datetime.time(17, 30))
        # Reload renders the saved values (check a substring without the
        # apostrophe: HTML attribute values escape ' to &#x27;).
        response = self.client.get(reverse("business_settings"))
        self.assertContains(response, "IT Consulting")


class ClientTest(TestCase):
    """A3/A5: client CRUD, deactivation preserves referencing records."""

    def setUp(self):
        make_owner()
        self.client.login(username="owner", password=OWNER_PASSWORD)

    def test_create_edit_reload(self):
        response = self.client.post(
            reverse("client_create"),
            {
                "name": "Acme Corp",
                "email": "billing@acme.example",
                "default_payment_term": "net_30",
                "late_payment_wording": "Late payment may be discussed.",
            },
        )
        client = Client.objects.get(name="Acme Corp")
        self.assertRedirects(response, reverse("client_detail", args=[client.pk]))
        self.assertEqual(client.default_payment_term, "net_30")

        response = self.client.post(
            reverse("client_detail", args=[client.pk]),
            {
                "name": "Acme Corp",
                "email": "ap@acme.example",
                "default_payment_term": "net_30",
                "late_payment_wording": "Late payment may be discussed.",
            },
        )
        client.refresh_from_db()
        self.assertEqual(client.email, "ap@acme.example")
        response = self.client.get(reverse("client_detail", args=[client.pk]))
        self.assertContains(response, "ap@acme.example")

    def test_deactivate_preserves_engagement_and_rates(self):
        client = Client.objects.create(name="Acme Corp")
        engagement = Engagement.objects.create(
            client=client, description="IT Support Services", expected_weekly_hours=Decimal("40")
        )
        EffectiveRate.objects.create(
            engagement=engagement, effective_from="2026-01-01", hourly_cents=10000
        )
        response = self.client.post(reverse("client_toggle", args=[client.pk]), {"toggle": "1"})
        self.assertRedirects(response, reverse("client_detail", args=[client.pk]))
        client.refresh_from_db()
        self.assertFalse(client.is_active)
        # History survives: engagement and rate are intact and queryable.
        engagement.refresh_from_db()
        self.assertTrue(Engagement.objects.filter(pk=engagement.pk).exists())
        self.assertEqual(EffectiveRate.objects.get(engagement=engagement).hourly_cents, 10000)
        # Detail page still renders with its engagements listed.
        response = self.client.get(reverse("client_detail", args=[client.pk]))
        self.assertContains(response, "IT Support Services")
        self.assertContains(response, "inactive")

    def test_reactivate(self):
        client = Client.objects.create(name="Acme Corp", is_active=False)
        self.client.post(reverse("client_toggle", args=[client.pk]), {"toggle": "1"})
        client.refresh_from_db()
        self.assertTrue(client.is_active)


class EngagementRateTest(TestCase):
    """A4/A8: engagement defaults, append-only rates, integer cents."""

    def setUp(self):
        make_owner()
        self.client.login(username="owner", password=OWNER_PASSWORD)
        self.client_obj = Client.objects.create(name="Acme Corp")
        self.engagement = Engagement.objects.create(
            client=self.client_obj, description="IT Support Services", expected_weekly_hours=Decimal("40")
        )

    def test_expected_hours_default_is_40(self):
        other = Engagement.objects.create(client=self.client_obj, description="Break/Fix")
        self.assertEqual(other.expected_weekly_hours, Decimal("40"))

    def test_rate_date_uses_browser_calendar_control(self):
        response = self.client.get(reverse("engagement_detail", args=[self.engagement.pk]))
        self.assertContains(response, 'type="date" name="effective_from"')

    def test_add_rates_stored_as_integer_cents(self):
        self.client.post(
            reverse("engagement_detail", args=[self.engagement.pk]),
            {"add_rate": "1", "effective_from": "2026-01-01", "hourly_rate": "100.00"},
        )
        self.client.post(
            reverse("engagement_detail", args=[self.engagement.pk]),
            {"add_rate": "1", "effective_from": "2026-07-01", "hourly_rate": "110.00"},
        )
        rates = list(self.engagement.rates.order_by("effective_from"))
        self.assertEqual([r.hourly_cents for r in rates], [10000, 11000])

    def test_fractional_dollars_convert_exactly(self):
        self.client.post(
            reverse("engagement_detail", args=[self.engagement.pk]),
            {"add_rate": "1", "effective_from": "2026-01-01", "hourly_rate": "100.50"},
        )
        rate = self.engagement.rates.get()
        self.assertEqual(rate.hourly_cents, 10050)

    def test_duplicate_effective_date_rejected(self):
        EffectiveRate.objects.create(
            engagement=self.engagement, effective_from="2026-01-01", hourly_cents=10000
        )
        response = self.client.post(
            reverse("engagement_detail", args=[self.engagement.pk]),
            {"add_rate": "1", "effective_from": "2026-01-01", "hourly_rate": "120.00"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already exists for this engagement")
        self.assertEqual(self.engagement.rates.count(), 1)
        self.assertEqual(self.engagement.rates.get().hourly_cents, 10000)

    def test_editing_engagement_does_not_change_rates(self):
        EffectiveRate.objects.create(
            engagement=self.engagement, effective_from="2026-01-01", hourly_cents=10000
        )
        self.client.post(
            reverse("engagement_detail", args=[self.engagement.pk]),
            {
                "client": self.client_obj.pk,
                "new_service_name": "IT Support Services",
                "description": "IT Support Services (updated)",
                "expected_weekly_hours": "35.00",
            },
        )
        self.engagement.refresh_from_db()
        self.assertEqual(self.engagement.description, "IT Support Services (updated)")
        self.assertEqual(self.engagement.rates.get().hourly_cents, 10000)

    def test_rate_column_is_integer_not_float(self):
        from django.db import connection

        field = EffectiveRate._meta.get_field("hourly_cents")
        self.assertIn(
            field.get_internal_type(),
            ("PositiveBigIntegerField", "BigIntegerField", "PositiveIntegerField", "IntegerField"),
        )
        with connection.cursor() as cursor:
            cursor.execute("SELECT sql FROM sqlite_master WHERE name='core_effectiverate'")
            ddl = cursor.fetchone()[0].lower()
        # Django 5.2 maps PositiveBigIntegerField to an unsigned integer type
        # on SQLite — integer storage, never float.
        self.assertIn("\"hourly_cents\" bigint unsigned", ddl)

    def test_zero_rate_rejected(self):
        response = self.client.post(
            reverse("engagement_detail", args=[self.engagement.pk]),
            {"add_rate": "1", "effective_from": "2026-01-01", "hourly_rate": "0.00"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.engagement.rates.count(), 0)


class EngagementTermsTest(TestCase):
    """F-1: engagement-level term/wording defaults and M0 precedence.

    M0_INVOICE_CONTRACT.md "Terms and due dates": invoice override ->
    engagement default -> client default -> business default.
    """

    def setUp(self):
        make_owner()
        self.client.login(username="owner", password=OWNER_PASSWORD)
        self.business = Business.objects.create(name="Sample IT")  # net_15, no wording
        self.client_obj = Client.objects.create(
            name="Acme Corp", default_payment_term="net_30",
            late_payment_wording="Late fees may be discussed.",
        )

    def test_engagement_stores_optional_term_and_wording(self):
        response = self.client.post(
            reverse("engagement_create"),
            {
                "client": self.client_obj.pk,
                "new_service_name": "IT Support Services",
                "description": "IT Support Services",
                "expected_weekly_hours": "40.00",
                "default_payment_term": "net_45",
                "late_payment_wording": "Net 45; late balances are discussed first.",
            },
        )
        engagement = Engagement.objects.get(description="IT Support Services")
        self.assertRedirects(response, reverse("engagement_detail", args=[engagement.pk]))
        self.assertEqual(engagement.default_payment_term, "net_45")
        self.assertEqual(engagement.late_payment_wording, "Net 45; late balances are discussed first.")

    def test_blank_engagement_fields_inherit_client(self):
        engagement = Engagement.objects.create(
            client=self.client_obj, description="Break/Fix"
        )
        self.assertEqual(engagement.default_payment_term, "")
        self.assertEqual(engagement.late_payment_wording, "")
        # Resolution falls through to the client default.
        from .terms import resolve_late_wording, resolve_payment_term

        self.assertEqual(resolve_payment_term(self.business, self.client_obj, engagement), "net_30")
        self.assertEqual(
            resolve_late_wording(self.business, self.client_obj, engagement),
            "Late fees may be discussed.",
        )

    def test_precedence_engagement_beats_client_beats_business(self):
        from .terms import resolve_late_wording, resolve_payment_term

        engagement = Engagement.objects.create(
            client=self.client_obj,
            description="IT Support Services",
            default_payment_term="net_45",
            late_payment_wording="Engagement wording.",
        )
        # Engagement set -> engagement wins.
        self.assertEqual(resolve_payment_term(self.business, self.client_obj, engagement), "net_45")
        self.assertEqual(resolve_late_wording(self.business, self.client_obj, engagement), "Engagement wording.")
        # Engagement blank -> client wins.
        engagement.default_payment_term = ""
        engagement.late_payment_wording = ""
        self.assertEqual(resolve_payment_term(self.business, self.client_obj, engagement), "net_30")
        self.assertEqual(
            resolve_late_wording(self.business, self.client_obj, engagement),
            "Late fees may be discussed.",
        )
        # Client blank too -> business wins.
        self.client_obj.default_payment_term = ""
        self.client_obj.late_payment_wording = ""
        self.assertEqual(resolve_payment_term(self.business, self.client_obj, engagement), "net_15")
        self.assertEqual(resolve_late_wording(self.business, self.client_obj, engagement), "")

    def test_resolution_without_business_fails_closed(self):
        from .terms import MissingBusinessSettings, resolve_payment_term

        client = Client.objects.create(name="No business client")
        with self.assertRaises(MissingBusinessSettings):
            resolve_payment_term(None, client, None)

    def test_engagement_detail_renders_term_fields(self):
        engagement = Engagement.objects.create(
            client=self.client_obj, description="IT Support Services"
        )
        response = self.client.get(reverse("engagement_detail", args=[engagement.pk]))
        self.assertContains(response, "Default payment term")
        self.assertContains(response, "inherit the client")


class ServiceMenuTest(TestCase):
    """Owner review D-1: choose a reusable service or add one in context."""

    def setUp(self):
        make_owner()
        self.client.login(username="owner", password=OWNER_PASSWORD)
        self.client_obj = Client.objects.create(name="Acme Review")

    def test_add_service_from_engagement_and_reuse_it(self):
        response = self.client.post(reverse("engagement_create"), {
            "client": self.client_obj.pk, "new_service_name": "IT Support Services",
            "description": "", "expected_weekly_hours": "40.00",
        })
        self.assertEqual(response.status_code, 302)
        service = Service.objects.get(name="IT Support Services")
        first = Engagement.objects.get()
        self.assertEqual(first.service, service)
        self.assertEqual(first.description, "IT Support Services")
        other = Client.objects.create(name="Beta Review")
        response = self.client.post(reverse("engagement_create"), {
            "client": other.pk, "service": service.pk,
            "description": "IT Support Services - Beta", "expected_weekly_hours": "40.00",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Engagement.objects.count(), 2)
        self.assertEqual(Service.objects.count(), 1)
        self.assertEqual(Engagement.objects.get(client=other).description, "IT Support Services - Beta")

    def test_renaming_catalog_service_keeps_existing_description(self):
        service = Service.objects.create(name="IT Support Services")
        engagement = Engagement.objects.create(
            client=self.client_obj, service=service, description="Acme IT Support"
        )
        response = self.client.post(reverse("service_update", args=[service.pk]), {
            "name": "Managed IT Support"
        })
        self.assertRedirects(response, reverse("service_list"))
        engagement.refresh_from_db()
        self.assertEqual(engagement.description, "Acme IT Support")
        self.assertEqual(engagement.service.name, "Managed IT Support")

    def test_choose_or_create_service_but_not_both(self):
        service = Service.objects.create(name="IT Support Services")
        response = self.client.post(reverse("engagement_create"), {
            "client": self.client_obj.pk, "service": service.pk,
            "new_service_name": "Field Support", "expected_weekly_hours": "40.00",
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "not both")
        self.assertEqual(Engagement.objects.count(), 0)
        self.assertFalse(Service.objects.filter(name="Field Support").exists())


class RateCorrectionTest(TestCase):
    """Owner review D-2: correction keeps the old fact and its reason."""

    def setUp(self):
        make_owner()
        self.client.login(username="owner", password=OWNER_PASSWORD)
        client = Client.objects.create(name="Acme Review")
        service = Service.objects.create(name="IT Support Services")
        self.engagement = Engagement.objects.create(
            client=client, service=service, description="IT Support Services"
        )
        self.original = EffectiveRate.objects.create(
            engagement=self.engagement, effective_from="2026-07-01", hourly_cents=11000
        )

    def test_correction_preserves_original_and_shows_reason(self):
        response = self.client.post(reverse("rate_correct", args=[self.original.pk]), {
            "effective_from": "2026-07-01", "hourly_rate": "115.00",
            "reason": "Typo in agreed rate", "confirm": "on",
        })
        self.assertRedirects(response, reverse("engagement_detail", args=[self.engagement.pk]))
        self.original.refresh_from_db()
        replacement = EffectiveRate.objects.get(supersedes=self.original)
        self.assertFalse(self.original.is_current)
        self.assertEqual(self.original.hourly_cents, 11000)
        self.assertEqual(replacement.hourly_cents, 11500)
        self.assertTrue(replacement.is_current)
        self.assertEqual(replacement.correction_reason, "Typo in agreed rate")
        page = self.client.get(reverse("engagement_detail", args=[self.engagement.pk]))
        self.assertContains(page, "superseded")
        self.assertContains(page, "Typo in agreed rate")

    def test_correction_requires_confirmation_and_a_change(self):
        url = reverse("rate_correct", args=[self.original.pk])
        unconfirmed = self.client.post(url, {
            "effective_from": "2026-07-01", "hourly_rate": "115.00",
            "reason": "Typo",
        })
        self.assertEqual(unconfirmed.status_code, 200)
        unchanged = self.client.post(url, {
            "effective_from": "2026-07-01", "hourly_rate": "110.00",
            "reason": "No change", "confirm": "on",
        })
        self.assertContains(unchanged, "Change the date or hourly rate")
        self.assertEqual(EffectiveRate.objects.count(), 1)

    def test_date_correction_and_duplicate_current_date(self):
        another = EffectiveRate.objects.create(
            engagement=self.engagement, effective_from="2026-08-01", hourly_cents=12000
        )
        url = reverse("rate_correct", args=[self.original.pk])
        duplicate = self.client.post(url, {
            "effective_from": "2026-08-01", "hourly_rate": "115.00",
            "reason": "Wrong date", "confirm": "on",
        })
        self.assertContains(duplicate, "Another current rate already uses this date")
        self.assertEqual(EffectiveRate.objects.count(), 2)
        corrected = self.client.post(url, {
            "effective_from": "2026-06-30", "hourly_rate": "110.00",
            "reason": "Wrong date", "confirm": "on",
        })
        self.assertEqual(corrected.status_code, 302)
        self.assertEqual(another.hourly_cents, 12000)
        self.assertEqual(EffectiveRate.objects.get(supersedes=self.original).effective_from.isoformat(), "2026-06-30")

    def test_saved_rate_fact_cannot_be_silently_overwritten(self):
        self.original.hourly_cents = 9999
        with self.assertRaises(ValidationError):
            self.original.save()
        self.assertEqual(EffectiveRate.objects.get(pk=self.original.pk).hourly_cents, 11000)

    def test_second_correction_extends_history_without_editing_prior_rows(self):
        first = self.client.post(reverse("rate_correct", args=[self.original.pk]), {
            "effective_from": "2026-07-01", "hourly_rate": "115.00",
            "reason": "First correction", "confirm": "on",
        })
        self.assertEqual(first.status_code, 302)
        middle = EffectiveRate.objects.get(supersedes=self.original)
        old_url = reverse("rate_correct", args=[self.original.pk])
        self.assertEqual(self.client.get(old_url).status_code, 302)
        second = self.client.post(reverse("rate_correct", args=[middle.pk]), {
            "effective_from": "2026-07-01", "hourly_rate": "116.00",
            "reason": "Contract clarification", "confirm": "on",
        })
        self.assertEqual(second.status_code, 302)
        latest = EffectiveRate.objects.get(supersedes=middle)
        self.assertEqual(
            list(EffectiveRate.objects.filter(is_current=True).values_list("hourly_cents", flat=True)),
            [11600],
        )
        self.assertEqual(middle.hourly_cents, 11500)
        self.assertEqual(latest.correction_reason, "Contract clarification")

class ExpenseCategoryTest(TestCase):
    """A5/A6: seeded starters, add, deactivation preserves history."""

    def setUp(self):
        make_owner()
        self.client.login(username="owner", password=OWNER_PASSWORD)

    def test_starter_categories_seeded(self):
        names = set(ExpenseCategory.objects.values_list("name", flat=True))
        self.assertEqual(names, set(ExpenseCategory.STARTER_NAMES))
        self.assertEqual(len(names), 13)
        self.assertTrue(ExpenseCategory.objects.filter(name="Other / Needs Review").exists())

    def test_add_new_category(self):
        response = self.client.post(reverse("category_create"), {"name": "Freelance Tools"})
        self.assertRedirects(response, reverse("category_list"))
        self.assertTrue(ExpenseCategory.objects.filter(name="Freelance Tools").exists())

    def test_duplicate_name_rejected(self):
        response = self.client.post(reverse("category_create"), {"name": "Travel"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ExpenseCategory.objects.filter(name="Travel").count(), 1)

    def test_deactivate_preserves_row(self):
        travel = ExpenseCategory.objects.get(name="Travel")
        self.client.post(reverse("category_toggle", args=[travel.pk]), {"toggle": "1"})
        travel.refresh_from_db()
        self.assertFalse(travel.is_active)
        self.assertTrue(ExpenseCategory.objects.filter(pk=travel.pk).exists())
        response = self.client.get(reverse("category_list"))
        self.assertContains(response, "Travel")
        self.assertContains(response, "inactive")

    def test_reactivate(self):
        travel = ExpenseCategory.objects.get(name="Travel")
        travel.is_active = False
        travel.save()
        self.client.post(reverse("category_toggle", args=[travel.pk]), {"toggle": "1"})
        travel.refresh_from_db()
        self.assertTrue(travel.is_active)


class PaymentSourceTest(TestCase):
    """A6: payment sources with ownership hint."""

    def setUp(self):
        make_owner()
        self.client.login(username="owner", password=OWNER_PASSWORD)

    def test_create_and_edit_ownership(self):
        response = self.client.post(
            reverse("payment_source_create"), {"name": "Personal checking", "ownership": "personal"}
        )
        source = PaymentSource.objects.get(name="Personal checking")
        self.assertRedirects(response, reverse("payment_source_list"))
        self.assertEqual(source.ownership, "personal")

        self.client.post(
            reverse("payment_source_update", args=[source.pk]),
            {"name": "Personal checking (First Bank)", "ownership": "personal"},
        )
        source.refresh_from_db()
        self.assertEqual(source.name, "Personal checking (First Bank)")

        response = self.client.get(reverse("payment_source_list"))
        self.assertContains(response, "Personal checking (First Bank)")

    def test_business_and_cash_sources(self):
        PaymentSource.objects.create(name="Business Visa", ownership="business")
        PaymentSource.objects.create(name="Cash", ownership="other")
        self.assertEqual(PaymentSource.objects.count(), 2)


class FinancialAccountTest(TestCase):
    """A7: account definitions per DEC-CUT-002."""

    def setUp(self):
        make_owner()
        self.client.login(username="owner", password=OWNER_PASSWORD)

    def test_create_personal_checking_and_business_card(self):
        self.client.post(
            reverse("account_create"),
            {
                "name": "Personal checking — First Bank",
                "account_type": "checking",
                "ownership": "personal",
                "institution": "First Bank",
                "last4": "1234",
            },
        )
        self.client.post(
            reverse("account_create"),
            {
                "name": "Business Visa",
                "account_type": "credit_card",
                "ownership": "business",
                "institution": "Card Co",
                "last4": "5678",
            },
        )
        self.assertEqual(FinancialAccount.objects.count(), 2)
        account = FinancialAccount.objects.get(name="Personal checking — First Bank")
        self.assertEqual(account.account_type, "checking")
        self.assertEqual(account.ownership, "personal")
        self.assertEqual(account.last4, "1234")
        response = self.client.get(reverse("account_list"))
        self.assertContains(response, "Business Visa")

    def test_edit_institution(self):
        account = FinancialAccount.objects.create(
            name="Personal checking", account_type="checking", ownership="personal"
        )
        self.client.post(
            reverse("account_update", args=[account.pk]),
            {
                "name": "Personal checking",
                "account_type": "checking",
                "ownership": "personal",
                "institution": "First Bank",
                "last4": "1234",
            },
        )
        account.refresh_from_db()
        self.assertEqual(account.institution, "First Bank")

    def test_last4_validation(self):
        response = self.client.post(
            reverse("account_create"),
            {
                "name": "Bad account",
                "account_type": "checking",
                "ownership": "personal",
                "institution": "",
                "last4": "12AB",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(FinancialAccount.objects.filter(name="Bad account").exists())

    def test_deactivate_preserves_definition(self):
        account = FinancialAccount.objects.create(
            name="Old card", account_type="credit_card", ownership="business"
        )
        self.client.post(reverse("account_toggle", args=[account.pk]), {"toggle": "1"})
        account.refresh_from_db()
        self.assertFalse(account.is_active)
        self.assertTrue(FinancialAccount.objects.filter(pk=account.pk).exists())


class LaunchLimitsTest(TestCase):
    """F-4: one Business record, USD-only configuration, one owner account."""

    def setUp(self):
        make_owner()
        self.client.login(username="owner", password=OWNER_PASSWORD)

    def test_second_business_record_rejected(self):
        Business.objects.create(name="Sample IT")
        with self.assertRaises(ValidationError):
            Business.objects.create(name="Second LLC")
        self.assertEqual(Business.objects.count(), 1)

    def test_business_settings_view_edits_existing_record_in_place(self):
        business = Business.objects.create(name="Sample IT")
        response = self.client.post(
            reverse("business_settings"),
            {
                "name": "Renamed IT",
                "currency": "USD",
                "default_payment_term": "net_15",
                "late_payment_wording": "",
                "confirmation_weekday": "fri",
                "confirmation_time": "18:00",
            },
        )
        self.assertRedirects(response, reverse("home"))
        self.assertEqual(Business.objects.count(), 1)
        business.refresh_from_db()
        self.assertEqual(business.name, "Renamed IT")

    def test_non_usd_currency_rejected_by_model(self):
        business = Business(name="X", currency="EUR")
        with self.assertRaises(ValidationError):
            business.full_clean()

    def test_non_usd_currency_rejected_by_form(self):
        form = BusinessForm(
            {
                "name": "X",
                "currency": "EUR",
                "default_payment_term": "net_15",
                "late_payment_wording": "",
                "confirmation_weekday": "fri",
                "confirmation_time": "18:00",
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("currency", form.errors)

    def test_financial_account_currency_is_usd_only(self):
        account = FinancialAccount(
            name="A", account_type="checking", ownership="personal", currency="EUR"
        )
        with self.assertRaises(ValidationError):
            account.full_clean()
        ok = FinancialAccount(name="A", account_type="checking", ownership="personal")
        ok.full_clean()  # no error
        self.assertEqual(ok.currency, "USD")


class CreateOwnerCommandTest(TestCase):
    """F-4: one owner account; password validated; idempotent for the
    existing username."""

    def test_creates_owner_with_valid_password(self):
        out = StringIO()
        with with_env(OWNER_PASSWORD=OWNER_PASSWORD):
            call_command("create_owner", "--username", "owner", stdout=out)
        self.assertTrue(User.objects.filter(username="owner").exists())
        self.assertIn("Created owner account", out.getvalue())

    def test_rejects_second_username(self):
        User.objects.create_user(username="owner", password=OWNER_PASSWORD)
        with with_env(OWNER_PASSWORD=OWNER_PASSWORD):
            with self.assertRaises(CommandError) as ctx:
                call_command("create_owner", "--username", "impostor", stdout=StringIO())
        self.assertIn("one owner", str(ctx.exception))
        self.assertFalse(User.objects.filter(username="impostor").exists())

    def test_idempotent_for_existing_username(self):
        User.objects.create_user(username="owner", password=OWNER_PASSWORD)
        out = StringIO()
        with with_env(OWNER_PASSWORD=OWNER_PASSWORD):
            call_command("create_owner", "--username", "owner", stdout=out)
        self.assertIn("already exists", out.getvalue())
        self.assertEqual(User.objects.count(), 1)

    def test_rejects_weak_password(self):
        with with_env(OWNER_PASSWORD="123"):
            with self.assertRaises(CommandError) as ctx:
                call_command("create_owner", "--username", "owner", stdout=StringIO())
        self.assertIn("password", str(ctx.exception).lower())
        self.assertFalse(User.objects.exists())

    def test_requires_password_env(self):
        with with_env(OWNER_PASSWORD=None):
            with self.assertRaises(CommandError):
                call_command("create_owner", "--username", "owner", stdout=StringIO())
        self.assertFalse(User.objects.exists())


class ProductionSecurityTest(SimpleTestCase):
    """F-3: fail-closed secret key; trusted-proxy HTTPS without redirect loop."""

    def _run_manage_check(self, env_updates, deploy=False):
        import os
        import subprocess
        import sys
        from pathlib import Path

        from django.conf import settings

        env = dict(os.environ)
        env.pop("DJANGO_SECRET_KEY", None)
        env.pop("DJANGO_DATA_DIR", None)
        env.update(env_updates)
        args = [sys.executable, "manage.py", "check"]
        if deploy:
            args.append("--deploy")
        return subprocess.run(
            args,
            cwd=Path(settings.BASE_DIR), env=env,
            capture_output=True, text=True, timeout=180,
        )

    def test_production_without_secret_key_fails_closed(self):
        # Fails at settings import time, before any check runs.
        result = self._run_manage_check({"DJANGO_DEBUG": "0"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DJANGO_SECRET_KEY", result.stdout + result.stderr)

    def test_production_with_strong_synthetic_key_passes_deploy_check(self):
        result = self._run_manage_check(
            {
                "DJANGO_DEBUG": "0",
                "DJANGO_SECRET_KEY": "synthetic-test-" + "s" * 44,
                "DJANGO_ALLOWED_HOSTS": "books.example.local",
            },
            deploy=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_production_deploy_check_rejects_dev_fallback_key(self):
        result = self._run_manage_check(
            {
                "DJANGO_DEBUG": "0",
                "DJANGO_SECRET_KEY": "dev-insecure-key-change-me",
            },
            deploy=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("core.E002", result.stdout + result.stderr)

    def test_deploy_header_trust_depends_on_https_mode(self):
        from django.test import override_settings
        from core.checks import production_security_checks

        forwarded = ("HTTP_X_FORWARDED_PROTO", "https")
        for mode, header, expected in (
            ("proxy", None, {"core.E007"}),
            ("proxy", forwarded, set()),
            ("builtin", None, set()),
            ("builtin", forwarded, {"core.E011"}),
        ):
            with self.subTest(mode=mode, header=header), override_settings(
                DEBUG=False, BOOKS_SERVE_MODE=mode,
                SECURE_SSL_REDIRECT=True, SECURE_PROXY_SSL_HEADER=header,
            ):
                ids = {issue.id for issue in production_security_checks(None)}
                self.assertEqual(ids & {"core.E007", "core.E011"}, expected)

    def test_https_request_via_trusted_proxy_does_not_redirect(self):
        """Behind the proxy, X-Forwarded-Proto: https must not loop back into
        an https redirect (M1 review F-3)."""
        from django.test import override_settings

        with override_settings(
            DEBUG=False,
            SECURE_SSL_REDIRECT=True,
            SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
            SESSION_COOKIE_SECURE=True,
            CSRF_COOKIE_SECURE=True,
        ):
            response = self.client.get(reverse("login"), HTTP_X_FORWARDED_PROTO="https")
            self.assertEqual(response.status_code, 200)

    def test_plain_http_request_redirects_to_https(self):
        from django.test import override_settings

        with override_settings(
            DEBUG=False,
            SECURE_SSL_REDIRECT=True,
            SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
            SESSION_COOKIE_SECURE=True,
            CSRF_COOKIE_SECURE=True,
        ):
            response = self.client.get(reverse("login"))
            # Django's SecurityMiddleware issues a 301 permanent redirect.
            self.assertEqual(response.status_code, 301)
            self.assertTrue(response["Location"].startswith("https://"))


class StorageTest(TestCase):
    """F-2: file-backed SQLite in WAL mode; configurable data directory.

    Note: Django's SQLite test database is in-memory by default, so WAL is
    verified against a real file-backed database in a subprocess (the same
    code path a deployment uses).
    """

    def test_data_dir_default_keeps_local_dev_convenient(self):
        """Without DJANGO_DATA_DIR, the data directory stays inside the
        checkout (convenient local development); the DB file name is fixed.

        This default-settings fact has to be provable even when the surrounding
        test run deliberately sets DJANGO_DATA_DIR and DJANGO_TEST_DB to keep
        documents and the test database isolated. So it is checked in its own
        subprocess with those overrides removed *for that subprocess only*: the
        parent environment is never modified, and the subprocess imports settings
        without creating, migrating or connecting to any database. The custom-dir
        behavior itself is proven by the subprocess test below.
        """
        import json
        import os
        import subprocess
        import sys
        from pathlib import Path

        from django.conf import settings

        root = Path(settings.BASE_DIR)
        env = dict(os.environ)
        env.pop("DJANGO_DATA_DIR", None)  # default-settings probe only
        env.pop("DJANGO_TEST_DB", None)   # no isolated test database either
        env.pop("DJANGO_SECRET_KEY", None)
        env["DJANGO_DEBUG"] = "1"
        probe = (
            "import json, os\n"
            "from pathlib import Path\n"
            "os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'\n"
            "root = Path.cwd()\n"
            "before = sorted(p.name for p in (root / 'data').glob('db.sqlite3*')) if (root / 'data').is_dir() else []\n"
            "from django.conf import settings\n"
            "after = sorted(p.name for p in Path(settings.DATA_DIR).glob('db.sqlite3*'))\n"
            "print(json.dumps({'data_dir': str(Path(settings.DATA_DIR)), "
            "'db_name': str(settings.DATABASES['default']['NAME']), "
            "'new_db_files': [n for n in after if n not in before]}))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=root, env=env, capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        facts = json.loads(result.stdout.strip().splitlines()[-1])
        expected = root / "data"
        self.assertTrue(Path(facts["data_dir"]).is_dir())
        self.assertEqual(Path(facts["data_dir"]), expected)
        self.assertEqual(Path(facts["db_name"]), expected / "db.sqlite3")
        # Importing the default settings must not create a database in the checkout.
        self.assertEqual(facts["new_db_files"], [])

    def test_wal_enabled_and_database_usable_in_custom_data_dir(self):
        """A subprocess `manage.py migrate` with DJANGO_DATA_DIR set must put a
        working, WAL-mode database in the custom directory, not the checkout."""
        import json
        import os
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        from django.conf import settings

        root = Path(settings.BASE_DIR)
        env = dict(os.environ)
        env.pop("DJANGO_SECRET_KEY", None)
        env["DJANGO_DEBUG"] = "1"
        with tempfile.TemporaryDirectory(prefix="books-data-") as tmp:
            env["DJANGO_DATA_DIR"] = tmp
            result = subprocess.run(
                [sys.executable, "manage.py", "migrate", "--no-input"],
                cwd=root, env=env, capture_output=True, text=True, timeout=240,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            db_file = Path(tmp) / "db.sqlite3"
            self.assertTrue(db_file.is_file())
            # WAL must actually be enabled on the file-backed database.
            pragma_code = (
                "import sqlite3; c = sqlite3.connect(%s); "
                "print(c.execute('PRAGMA journal_mode;').fetchone()[0]); "
                "c.close()"
            ) % json.dumps(str(db_file))
            result3 = subprocess.run(
                [sys.executable, "-c", pragma_code],
                cwd=root, env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result3.returncode, 0, result3.stdout + result3.stderr)
            self.assertEqual(result3.stdout.strip().lower(), "wal")
            # The migrated database in the custom directory must be usable.
            result2 = subprocess.run(
                [sys.executable, "manage.py", "showmigrations", "core"],
                cwd=root, env=env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(result2.returncode, 0, result2.stdout + result2.stderr)
            self.assertIn("[X] 0001_initial", result2.stdout)
            self.assertIn("[X] 0003_engagement_terms", result2.stdout)


class M1BoundaryTest(TestCase):
    """A9: M1 contains no invoicing or ledger posting surface."""

    def test_no_invoice_or_ledger_models(self):
        from django.apps import apps

        model_names = {m._meta.model_name for m in apps.get_app_config("core").get_models()}
        # M1 models + M2-001 work-week models + M2-002 invoice models + M2-003 purchase models
        expected = {
            "business",
            "client",
            "service",
            "engagement",
            "effectiverate",
            "expensecategory",
            "paymentsource",
            "financialaccount",
            "workweek",
            "workadjustment",
            "workweekevent",
            "invoice",
            "invoiceworkallocation",
            "invoiceratesegment",
            "reimbursablepurchase",
            "purchaseallocation",
            "receiptdocument",
            "purchasecorrection",
            "mileagerate",
            "mileagetrip",
            "mileagetripallocation",
            "invoicenumbersequence",
            "invoicenumberreservation",
            "invoicepdf",
            "legacycoverage",
            "legacyinvoice",
            "invoicerevision",
            "invoicesourcechange",
            # W8a (M2 second-round F3): owner-controlled holiday calendar
            "acceptedholidaycalendar",
            "acceptedholiday",
            "opmfetchchoice",
            # M3-002 (activated 2026-10-09 under M3_ACTIVATION.md): operational
            # client-money receipt/application records and their audit trail.
            # These are NOT ledger posting or client credit (M3-003) or M4+.
            "clientpayment",
            "paymentapplication",
            "paymentcorrection",
            # M3-003: purpose classification of a receipt's remainder and the
            # two-stage refund (intent + confirmed disbursement). Still no
            # ledger posting and no client-credit liability model.
            "clientfundclassification",
            "refundintent",
            "refund",
            # M3-004: reviewable funded-correction proposal (operational only;
            # it moves real applications and records excess credit, never a
            # ledger posting or a fabricated refund).
            "fundedcorrectionproposal",
            # M3-004 R10: the distinct excess credit freed by a funded
            # correction, applied or refunded under its own identity/balance
            # (M3_M4_HANDOFF.md funding provenance). It is NOT a client-credit
            # liability model and never a ledger posting.
            "correctioncredit",
            # Owner remediation 2026-10-11: audited repair of pre-existing invalid
            # retraction evidence. It preserves the original evidence and never
            # posts to a ledger or fabricates a refund.
            "retractionrepairaudit",
            # M4-001 (activated 2026-11-08 under M4_001_TICKET.md): ledger chart +
            # journal STRUCTURE and reference roles only. No posting service, no
            # opening balances, no postings, no balance enforcement (M4-002).
            "ledgeraccount",
            "journalentry",
            "journalline",
            # M4-002 (activated 2026-11-08 under M4_002_TICKET.md): the posting
            # identity/audit record that enforces event/revision uniqueness in
            # the database and stores the canonical fact snapshot. The posting
            # service itself lives in core.posting, not in models.py. It is not
            # an expense, import, client-credit liability or report model.
            "postingrecord",
            # M4-002 evidence linkage: EvidenceLink is the append-only evidence
            # lineage for a PostingRecord; concurrent appends are preserved and
            # duplicates are idempotent.
            "evidencelink",
            # M4-004 (activated 2026-11-08 under M4_004_TICKET.md): the mutable
            # period-impact record written by a ledger correction command, and the
            # statement-reconciliation status record (reconciled / needs-recheck /
            # locked) that a correction can move. Neither is a posted record; the
            # correction service itself lives in core.ledger_corrections.
            "periodimpact",
            "statementreconciliation",
            # M4-003 C1a/C2b (activated under M4_003_TICKET.md): the owner-reviewed
            # four-part split of one accepted receipt, and the reviewed composition
            # of the funds a funded correction frees. Both record reviewed facts
            # that a later confirmation posts from; neither is itself a posting.
            "receiptcomponentreview",
            "correctioncreditreview",
            # M4-005 C3 (activated under M4_005_TICKET.md): guided source-backed
            # historical backfill — the batch identity, its per-source items, and
            # the durable correction record for a reviewed backfilled source. They
            # record guided history and its correction lineage; the batch service
            # itself lives in core.historical_batch.
            "historicalbackfillbatch",
            "historicalbatchitem",
            "historicalbatchcorrection",
            # M5-001 (activated 2026-11-27 under the M5_ROADMAP.md first dispatch
            # draft): expense capture and evidence. ExpenseCapture is the durable
            # source identity (idempotent capture_token retry) and ExpenseReceiptFile
            # preserves protected receipt revisions. Neither is a posting, a review
            # decision, or a ledger model: a capture or attachment creates zero
            # journal entries; review confirmation arrives in M5-002+.
            "expensecapture",
            "expensereceiptfile",
            # M5-002 step 1: the immutable reviewed classification, exact
            # business/personal split, funding account and category behind one
            # capture, with its preview digest and canonical posting link. It
            # records a reviewed decision; it is not itself a journal line, and
            # the review/confirm service and correction history arrive later.
            "expensereview",
            # M5-004 step 1 (schema only): the immutable recorded vendor refund
            # against a reviewed expense, and the immutable recorded correction of
            # a reviewed expense's facts. Both link the original/reversal postings
            # and their canonical posted decision; neither is a journal line, and
            # the guided confirm service, remaining-cap enforcement and
            # period-lock/reconciliation recheck arrive in later M5-004 steps.
            "expenserefund",
            "expensecorrection",
            # M6-001 (schema only): the owner-declared statement-file mapping
            # version, one stored statement file with its preview facts, and the
            # previewed rows of that import. They preserve the file and what the
            # parser read from it; none of them registers a bookkeeping source or
            # posts anything. The parse/confirm service, duplicate and transfer
            # detection, and row reliability arrive in M6-002.
            "statementimportprofile",
            "statementimport",
            "statementimportrow",
            # M6-002 (schema only): the canonical account-scoped register movement
            # with its immutable date/cents snapshot, and the append-only provenance
            # rows binding each accepted import occurrence to it. Neither registers a
            # posting: the registration and ambiguity service arrives later.
            "statementmovement",
            "statementmovementsource",
            # M6-002 (confirmation step): the durable idempotent receipt of one
            # register confirmation — actual actor, request id, the preview and input
            # signatures it bound to, the owner's explicit overlap decisions and the
            # recorded outcome. It records a resolution decision, never a posting.
            "statementregisterconfirmation",
            "statementinterpretationdecision",
            # M6-003 (evidence-only slice): the durable claim that one register
            # movement is one already-recorded economic event, naming the exact
            # reviewed posting revision and the digests of the reviewed facts. It
            # records a resolution decision and attaches csv_row evidence through
            # posting.link_evidence; it is not a posting, journal, receipt or
            # expense row, and paired transfers stay a later slice.
            "statementmovementresolution",
            # M6-004 (the reviewed pre-anchor historical-expense seam): the durable
            # source-backed item one reviewed historical-expense batch posted — the
            # register movement and accepted expense review it reviewed, the canonical
            # event and opening bridge entries it wrote, and the reviewed gross at the
            # original economic date. It records reviewed backfill history and names the
            # batch behind a posting; it is not itself a posting, journal line, receipt
            # or expense row. The M6-004 correction slice adds its durable correction
            # row: the reviewed category/split decision, the revision it superseded and
            # the replacement posting and bridge it produced, with the preserved old and
            # new journal and bridge facts. It is immutable and never rewrites the item,
            # the review or the original posting.
            "historicalexpensebatchitem",
            "historicalexpensecorrection",
            # M6-005 (checkpoint 2a): the immutable, account-scoped identity of one
            # protected original statement file preserved for the later reconciliation
            # confirmation — stable UUID, content hash, exact byte size, safe display
            # filename, owner and time, with the bytes in private document storage.
            # It preserves evidence (including for a valid zero-activity month, where
            # an empty import is never coverage); it confirms no review, registers no
            # source row and posts nothing.
            "statementreconciliationevidence",
            # M6-005 (checkpoint 2b): the append-only review one owner confirmed —
            # stable request UUID, the checkpoint and protected evidence it binds,
            # reviewer and time, the checkpoint revision it reviewed, the exact
            # previewed snapshot at the digest the owner reviewed, and what each
            # cited coverage range actually resolved to. It records no posting,
            # touches no ledger row, and is immutable and undeletable; a recheck
            # arrives as the checkpoint's next revision, never as an edit here.
            "statementreconciliationreview",
            # M7-003: the owner's durable month review decision — stable review
            # and request UUIDs, the calendar month and revision, reviewer, time
            # and the owner's own words, the exact readiness facts and disclosed
            # follow-ups the confirmation revalidated, and the SHA-256 digests
            # that make a replay recognisable and a stale preview refused. It
            # records an operational review decision; it posts nothing, changes
            # no reconciliation status, creates no PeriodImpact and is not a
            # formal period lock; a re-review arrives as the month's next
            # revision, never as an edit here.
            "monthreview",
            # M8 local scheduling metadata. No billing or ledger dependencies.
            "reminderdecision",
            "reminderoccurrence",
            "reminderrun",
            # M10-001/M10-003: the append-only audit receipt for one accepted
            # work-week command (core/week_changes.py), recording who changed
            # which week from revision to revision and which adjustment and
            # events that change produced. It is protected by database triggers
            # and by WeekChangeReceiptImmutableError. It is not an invoice,
            # ledger, posting, receivable, credit or report model, and no export
            # or invoice document reads it (core.tests_week_invoice_identity).
            "weekchangereceipt",
            # M13-001 slice A: per-book guided-setup progress (BookSetup) and
            # its saved-step markers (BookSetupStep). They record wizard
            # progress and a stale-submission claim number only: no business,
            # client, rate, numbering, invoice, posting, receivable or report
            # fact, and no network setting. They are not read by any export,
            # report or document path.
            "booksetup",
            "booksetupstep",
        }
        self.assertEqual(model_names, expected)
        # Client credit liability (M3-003) and other out-of-scope models remain
        # forbidden. The ledger models (ledgeraccount/journalentry/journalline)
        # are now authorized M4-001 structure, so they are no longer forbidden
        # here; their write boundary is enforced by core.tests_m4_001.
        forbidden = {"invoiceline", "clientcredit", "receipt", "businessevent"}
        self.assertTrue(model_names.isdisjoint(forbidden))

    def test_no_posting_code_paths(self):
        import core.models as m

        with open(m.__file__, encoding="utf-8") as fh:
            source = fh.read()
        # M4-001 adds the JournalEntry/JournalLine structure; M4-002 adds the
        # PostingRecord identity table. models.py still contains no posting
        # service or balance enforcement: the single validated posting boundary
        # lives in core.posting.post_event and is exercised by core.tests_m4_002.
        self.assertIn("class JournalEntry", source)
        self.assertIn("class JournalLine", source)
        self.assertIn("class PostingRecord", source)
        self.assertNotIn("def post", source)

        import core.posting as posting

        with open(posting.__file__, encoding="utf-8") as fh:
            posting_source = fh.read()
        self.assertIn("def post_event", posting_source)
        self.assertIn("def link_evidence", posting_source)
