"""M10-003 A acceptance tests — login context for week-change attribution.

Browser-level checks of the section A acceptance list (synthetic data only,
isolated storage): two browsers behind the same address (same REMOTE_ADDR),
two tabs, login rotation, no remembered label, changing or forgetting a
remembered label, same-name logins, a disabled account, an escaped label,
immutable past facts and pre-receipt (pre-0062) rows.

What is verified:
* a sign-in mints an independent random UUID per login — never the auth
  session key, the CSRF value, a password or a fingerprint;
* the optional friendly browser name is opt-in, bounded, escapable, forgettable
  and never read for authorization; sign-in and saving work with the device
  cookie absent and with JavaScript off;
* every ordinary 002 week command records that context on its receipt, and the
  detail and conflict pages show it through one receipt query, not one per row;
* past receipts keep the attribution they were written with, and rows written
  before audit receipts existed say attribution was not recorded.

No migrations, no admin changes, no owner data, no real database.
"""
import datetime as dt
import re
import uuid
from decimal import Decimal
from urllib.parse import unquote

from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.models import (
    WeekChangeReceipt, WeekChangeReceiptImmutableError, WorkWeek,
)
from core.tests_m2_001 import OWNER_PASSWORD, _make_base, _make_owner
from core.tests_workweek_navigation import _meta_from_html
from core.week_identity import (
    ATTRIBUTION_NOT_RECORDED, BROWSER_LABEL_COOKIE, BROWSER_LABEL_MAX_AGE,
    LOGIN_CONTEXT_NOT_RECORDED, MAX_LABEL_LENGTH, audit_reference,
    clean_browser_label, new_login_reference,
)
from core.workweeks import add_adjustment, confirm_week

MONDAY = dt.date(2026, 9, 14)
TUESDAY = dt.date(2026, 9, 15)
FRIDAY = dt.date(2026, 9, 18)


def _sign_in(client, *, label=None, remember=False,
             username="owner", password=OWNER_PASSWORD, secure=False):
    """Sign in through the real login view, as a browser submits this form.

    ``label=None`` omits the field entirely (a browser with the device cookie
    disabled and nothing typed); ``remember=False`` leaves the opt-in box
    unticked, which forgets a remembered name."""
    data = {"username": username, "password": password}
    if label is not None:
        data["browser_label"] = label
    if remember:
        data["remember_label"] = "on"
    return client.post(reverse("login"), data, secure=secure)


def _short(reference):
    return reference.replace("-", "")[:8]


class WeekIdentityTestBase(TestCase):
    """One 40-hour needs_confirmation week at revision 1 and one owner account."""

    def setUp(self):
        self.business, self.customer, self.service, self.engagement = _make_base()
        self.owner = _make_owner()
        self.week = WorkWeek.objects.create(
            engagement=self.engagement, service_start_date=MONDAY,
            service_end_date=FRIDAY, baseline_hours=Decimal("40"))

    # --- page helpers -------------------------------------------------------

    def detail_url(self):
        return reverse("workweek_detail", args=[self.week.pk])

    def html(self, client=None, url=None):
        client = client or self.client
        return client.get(url or self.detail_url()).content.decode()

    def signed_out_login_page(self):
        """The sign-in page as a visitor who is not signed in but shares this
        browser profile, carrying whatever name that profile remembered."""
        visitor = self.client_class()
        cookie = self.client.cookies.get(BROWSER_LABEL_COOKIE)
        if cookie:
            visitor.cookies[BROWSER_LABEL_COOKIE] = cookie.value
        return visitor.get(reverse("login")).content.decode()

    def meta(self, client=None, needle='id="confirm-hours"'):
        """Fresh rendered write credentials, exactly as the browser returns them."""
        client = client or self.client
        return _meta_from_html(self.html(client), needle)

    def post(self, client, name, extra=None, needle='id="confirm-hours"'):
        data = dict(self.meta(client, needle))
        data.update(extra or {})
        return client.post(reverse(f"workweek_{name}", args=[self.week.pk]), data)

    def add_adjustment_via_form(self, client, *, hours="-2", note="Browser edit"):
        return self.post(client, "add_adjustment", {
            "service_date": TUESDAY.isoformat(), "category": "Sick / Personal",
            "hours": hours, "note": note})

    def receipts(self):
        return list(WeekChangeReceipt.objects.filter(
            work_week=self.week).order_by("id"))

    def login_reference(self, client=None):
        return (client or self.client).session.get("login_reference", "")


# --- the login reference -----------------------------------------------------

class LoginReferenceTests(WeekIdentityTestBase):
    def test_sign_in_mints_an_independent_random_reference(self):
        response = _sign_in(self.client, label="Work laptop")
        self.assertRedirects(response, reverse("home"))
        reference = self.login_reference()
        uuid.UUID(reference)  # a canonical UUID, as the receipt column requires
        self.assertEqual(uuid.UUID(reference).version, 4)
        session = self.client.session
        # Never the session key, the CSRF value, the password, or a fingerprint.
        self.assertNotEqual(reference, session.session_key)
        self.assertNotEqual(reference, self.client.cookies[
            settings.SESSION_COOKIE_NAME].value)
        self.assertNotEqual(reference, self.client.cookies[
            settings.CSRF_COOKIE_NAME].value)
        self.assertNotIn(OWNER_PASSWORD, reference)
        self.assertEqual(session.get("browser_label"), "Work laptop")

    def test_each_sign_in_gets_its_own_reference(self):
        _sign_in(self.client, label="Work laptop")
        first = self.login_reference()
        self.client.logout()
        # An existing session that has not signed in again has no context yet.
        self.assertEqual(self.login_reference(), "")
        _sign_in(self.client, label="Work laptop")
        second = self.login_reference()
        self.assertNotEqual(first, second)
        self.assertNotEqual(new_login_reference(), new_login_reference())

    def test_existing_authenticated_session_keeps_working_as_a_fallback(self):
        """A session created before login context existed (M10-003 predates it):
        the week still saves, and the receipt records nothing invented."""
        self.client.force_login(self.owner)
        self.assertEqual(self.login_reference(), "")
        self.add_adjustment_via_form(self.client).status_code
        receipt = self.receipts()[0]
        self.assertEqual(receipt.login_reference, "")
        self.assertEqual(receipt.browser_label, "")
        self.assertContains(self.client.get(self.detail_url()),
                            LOGIN_CONTEXT_NOT_RECORDED)

    def test_no_credentials_or_references_appear_on_the_sign_in_page(self):
        _sign_in(self.client, label="Work laptop")
        session_key = self.client.session.session_key
        reference = self.login_reference()
        self.client.logout()
        page = self.html(url=reverse("login"))
        self.assertNotIn(session_key, page)
        self.assertNotIn(OWNER_PASSWORD, page)
        self.assertNotIn(reference, page)
        self.assertNotIn(reference.replace("-", ""), page)

    def test_throttling_and_no_public_signup_stay_intact(self):
        User.objects.create_user(username="throttle-user",
                                 password="throttle-password-12345")
        for _ in range(5):
            _sign_in(self.client, username="throttle-user", password="wrong-password")
        blocked = _sign_in(self.client, username="throttle-user",
                           password="throttle-password-12345")
        blocked_page = blocked.content.decode()
        self.assertContains(blocked, "Too many failed attempts", status_code=200)
        self.assertEqual(self.login_reference(), "")
        self.assertNotIn("Create account", blocked_page)
        self.assertNotIn("Sign up", blocked_page)

    def test_disabled_account_cannot_sign_in_or_record_context(self):
        disabled = User.objects.create_user(username="retired-owner",
                                            password="retired-password-12345")
        disabled.is_active = False
        disabled.save()
        response = _sign_in(self.client, username="retired-owner",
                            password="retired-password-12345",
                            label="Work laptop", remember=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "inactive")
        self.assertEqual(self.login_reference(), "")
        self.assertNotIn("browser_label", self.client.session)
        cookie = response.cookies.get(BROWSER_LABEL_COOKIE)
        self.assertTrue(cookie is None or cookie["max_age"] == 0)
        self.assertEqual(self.receipts(), [])


# --- the optional browser label ---------------------------------------------

class BrowserLabelCookieTests(WeekIdentityTestBase):
    def test_sign_in_offers_an_optional_label_and_explains_it(self):
        page = self.html(url=reverse("login"))
        self.assertIn('name="browser_label"', page)
        self.assertIn('name="remember_label"', page)
        self.assertIn("shared by everyone who uses this browser profile", page)
        self.assertIn("never decides whether you can sign in", page)

    def test_non_ascii_name_round_trips_in_ascii_cookie(self):
        response = _sign_in(self.client, label="Office – 50% 南", remember=True)
        self.assertTrue(response.cookies[BROWSER_LABEL_COOKIE].value.isascii())
        self.assertIn('value="Office – 50% 南"', self.signed_out_login_page())

    def test_remember_is_opt_in_and_the_cookie_is_bounded_and_safe(self):
        response = _sign_in(self.client, label="Work laptop", remember=True)
        cookie = response.cookies[BROWSER_LABEL_COOKIE]
        self.assertEqual(cookie.value, "Work%20laptop")
        self.assertEqual(cookie["max-age"], BROWSER_LABEL_MAX_AGE)
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"].lower(), "lax")
        self.assertEqual(cookie["path"], "/")
        # Plain HTTP with an insecure session policy: no Secure flag promised.
        self.assertFalse(cookie["secure"])

    def test_the_cookie_is_secure_behind_https_or_a_secure_session_policy(self):
        with self.settings(SESSION_COOKIE_SECURE=False):
            cookie = _sign_in(self.client, label="Work laptop",
                              remember=True, secure=True).cookies[BROWSER_LABEL_COOKIE]
            self.assertTrue(cookie["secure"])
        with self.settings(SESSION_COOKIE_SECURE=True):
            cookie = _sign_in(self.client, label="Work laptop",
                              remember=True).cookies[BROWSER_LABEL_COOKIE]
            self.assertTrue(cookie["secure"])

    def test_without_the_box_the_name_is_used_once_and_not_remembered(self):
        response = _sign_in(self.client, label="Work laptop")
        cookie = response.cookies[BROWSER_LABEL_COOKIE]
        self.assertEqual(cookie["max-age"], 0)
        self.assertEqual(cookie.value, "")
        self.assertNotIn('value="Work laptop"', self.signed_out_login_page())

    def test_forgetting_a_remembered_label(self):
        _sign_in(self.client, label="Work laptop", remember=True)
        self.assertIn('value="Work laptop"', self.signed_out_login_page())
        response = _sign_in(self.client, label="Work laptop", remember=False)
        cookie = response.cookies[BROWSER_LABEL_COOKIE]
        self.assertEqual(cookie["max-age"], 0)
        self.assertEqual(cookie.value, "")
        self.assertNotIn('value="Work laptop"', self.signed_out_login_page())

    def test_a_remembered_label_can_be_changed(self):
        _sign_in(self.client, label="Work laptop", remember=True)
        self.add_adjustment_via_form(self.client)
        self.assertIn('value="Work laptop"', self.signed_out_login_page())
        _sign_in(self.client, label="Home desktop", remember=True)
        self.assertEqual(self.client.cookies[BROWSER_LABEL_COOKIE].value,
                         "Home%20desktop")
        self.assertIn('value="Home desktop"', self.signed_out_login_page())
        self.add_adjustment_via_form(self.client, hours="-1", note="Later tab")
        first, second = self.receipts()
        self.assertEqual(first.browser_label, "Work laptop")
        self.assertEqual(second.browser_label, "Home desktop")

    def test_sign_in_and_saving_work_with_the_device_cookie_disabled(self):
        """No device-recognition cookie, nothing typed, no JavaScript."""
        response = _sign_in(self.client)
        self.assertRedirects(response, reverse("home"))
        self.assertEqual(self.client.session.get("browser_label"), "")
        self.assertTrue(self.add_adjustment_via_form(self.client).status_code)
        receipt = self.receipts()[0]
        self.assertEqual(receipt.browser_label, "")
        self.assertTrue(receipt.login_reference)
        self.assertIn(f"login {_short(receipt.login_reference)} · no browser name",
                      self.html())

    def test_a_label_survives_a_failed_sign_in_without_leaking_secrets(self):
        response = _sign_in(self.client, label="Work laptop", remember=True,
                            password="wrong-password")
        self.assertEqual(response.status_code, 200)
        self.assertIn('value="Work laptop"', response.content.decode())
        self.assertIn('name="remember_label"', response.content.decode())
        self.assertEqual(self.login_reference(), "")

    def test_labels_are_cleaned_to_one_bounded_printable_line(self):
        self.assertEqual(clean_browser_label("Work\nlaptop\tβ"), "Work laptop β")
        self.assertEqual(clean_browser_label("  work  laptop  "), "work laptop")
        self.assertEqual(clean_browser_label(None), "")
        self.assertEqual(clean_browser_label(17), "")
        self.assertEqual(clean_browser_label("a\r\nb\x00c\x1bd"), "a b c d")
        self.assertEqual(len(clean_browser_label("x" * 500)), MAX_LABEL_LENGTH)
        # The cleaned value is what the service accepts unchanged.
        _sign_in(self.client, label="Work\nlaptop\t" + "x" * 400, remember=True)
        self.add_adjustment_via_form(self.client)
        receipt = self.receipts()[0]
        self.assertEqual(receipt.browser_label,
                         self.client.session["browser_label"])
        self.assertLessEqual(len(receipt.browser_label), MAX_LABEL_LENGTH)

    def test_a_label_cannot_inject_a_second_cookie(self):
        """Control characters are removed, so a typed name stays one inert line."""
        label = "Work laptop\r\nSet-Cookie: evil=1"
        response = _sign_in(self.client, label=label, remember=True)
        stored = response.cookies[BROWSER_LABEL_COOKIE].value
        self.assertNotIn("\r", stored)
        self.assertNotIn("\n", stored)
        # The cookie holds the cleaned name percent-encoded (cookies are ASCII),
        # so the round-tripped value is what the sign-in form prefills.
        self.assertEqual(unquote(stored), clean_browser_label(label))
        self.assertNotIn("evil", response.cookies)
        self.assertNotIn("evil", self.client.cookies)
        self.assertEqual(
            sum(1 for name in response.cookies if name == BROWSER_LABEL_COOKIE), 1)
        self.add_adjustment_via_form(self.client)
        page = self.html()
        self.assertIn("Work laptop Set-Cookie: evil=1 · login ", page)


# --- attribution on the week pages -------------------------------------------

class WeekAttributionTests(WeekIdentityTestBase):
    def test_every_ordinary_week_command_records_the_login_context(self):
        _sign_in(self.client, label="Work laptop", remember=True)
        reference = self.login_reference()

        self.add_adjustment_via_form(self.client, note="Adjustment only")
        self.post(self.client, "confirm", {}, 'id="confirm-hours"')
        self.post(self.client, "correct",
                  {"reason": "Two hours entered incorrectly"},
                  needle='Change confirmed hours')
        self.post(self.client, "skip", {"reason": "Client site closed"},
                  needle='id="skip-reason"')
        self.post(self.client, "reopen", {"reason": "Work happened after all",
                                          "confirm": "on"}, needle='Reopen</button>')

        receipts = self.receipts()
        self.assertEqual([r.operation for r in receipts],
                         ["add_adjustment", "confirm", "start_correction",
                          "skip", "reopen"])
        for receipt in receipts:
            self.assertEqual(receipt.login_reference, str(uuid.UUID(reference)))
            self.assertEqual(receipt.browser_label, "Work laptop")
            self.assertEqual(receipt.source, "browser")

    def test_two_tabs_of_the_same_account_get_different_references(self):
        """Two tabs, one account, the same remembered name."""
        _sign_in(self.client, label="Work laptop", remember=True)
        other = self.client_class()
        _sign_in(other, label="Work laptop", remember=True)
        first, second = self.login_reference(), other.session["login_reference"]
        self.assertNotEqual(first, second)

        self.add_adjustment_via_form(self.client, hours="-2", note="Tab one")
        self.add_adjustment_via_form(other, hours="-1", note="Tab two")
        receipts = self.receipts()
        self.assertEqual(len(receipts), 2)
        self.assertEqual({r.browser_label for r in receipts}, {"Work laptop"})
        self.assertNotEqual(receipts[0].login_reference, receipts[1].login_reference)

        page = self.html()
        for receipt in receipts:
            self.assertIn(f"Work laptop · login {_short(receipt.login_reference)}",
                          page)

    def test_two_browsers_behind_the_same_address_are_distinguishable(self):
        """Same REMOTE_ADDR (one VPN exit), different logins, same label."""
        for client in (self.client, self.client_class()):
            self.assertEqual(
                client.get(self.detail_url()).wsgi_request.META["REMOTE_ADDR"],
                "127.0.0.1")
        _sign_in(self.client, label="Hotel wifi", remember=True)
        other = self.client_class()
        _sign_in(other, label="Hotel wifi", remember=True)
        self.add_adjustment_via_form(self.client, hours="-2", note="Laptop")
        self.add_adjustment_via_form(other, hours="-3", note="Phone")
        first, second = self.receipts()
        self.assertNotEqual(first.login_reference, second.login_reference)
        page = self.html()
        self.assertIn(f"Hotel wifi · login {_short(first.login_reference)}", page)
        self.assertIn(f"Hotel wifi · login {_short(second.login_reference)}", page)
        self.assertNotEqual(_short(first.login_reference),
                            _short(second.login_reference))

    def test_conflict_page_names_the_login_that_saved_the_competing_row(self):
        _sign_in(self.client, label="Work laptop", remember=True)
        other = self.client_class()
        _sign_in(other, label="Home desktop", remember=True)
        stale = self.meta(self.client)
        competing = self.add_adjustment_via_form(other, hours="-2", note="Saved first")
        self.assertEqual(competing.status_code, 302)
        response = self.client.post(
            reverse("workweek_add_adjustment", args=[self.week.pk]),
            {"service_date": TUESDAY.isoformat(), "category": "Sick / Personal",
             "hours": "-2", "note": "Stale tab", **stale})
        # The stale POST reuses credentials rendered before the competing save.
        self.assertEqual(response.status_code, 409)
        competing_reference = _short(self.receipts()[0].login_reference)
        self.assertIn(f"saved from Home desktop · login {competing_reference}",
                      response.content.decode())
        self.assertIn("Stale tab", response.content.decode())

    def test_attribution_never_adds_a_query_per_row(self):
        _sign_in(self.client, label="Work laptop")

        def query_count():
            with CaptureQueriesContext(connection) as captured:
                response = self.client.get(self.detail_url())
            self.assertEqual(response.status_code, 200)
            return len(captured.captured_queries)

        self.add_adjustment_via_form(self.client, hours="-1", note="One row")
        one_row = query_count()
        for index in range(4):
            self.add_adjustment_via_form(
                self.client, hours="-1", note=f"Extra row {index}")
        many_rows = query_count()
        self.assertEqual(len(self.receipts()), 5)
        self.assertEqual(one_row, many_rows)

    def test_no_login_reference_or_label_travels_in_the_write_form(self):
        _sign_in(self.client, label="Work laptop", remember=True)
        self.add_adjustment_via_form(self.client)
        page = self.html()
        self.assertNotIn('name="browser_label"', page)
        self.assertNotIn('name="login_reference"', page)
        self.assertNotIn(self.login_reference(), page)
        for hidden in re.findall(r'name="[^"]+" value="([^"]*)"', page):
            self.assertNotEqual(hidden, self.login_reference())

    def test_history_and_saved_adjustments_label_the_login_for_each_row(self):
        _sign_in(self.client, label="Work laptop", remember=True)
        self.add_adjustment_via_form(self.client)
        self.post(self.client, "confirm", {}, 'id="confirm-hours"')
        reference = _short(self.login_reference())
        page = self.html()
        self.assertIn("Saved from", page)
        self.assertEqual(page.count(f"Work laptop · login {reference}"), 2)

    def test_pre_receipt_rows_say_attribution_was_not_recorded(self):
        """Rows written before audit receipts existed keep their real evidence."""
        self.client.force_login(self.owner)
        add_adjustment(self.week, TUESDAY, "Other", Decimal("-2"), "Legacy entry")
        confirm_week(self.week, actor="owner")
        self.assertEqual(self.receipts(), [])
        page = self.html()
        self.assertIn("Legacy entry", page)
        self.assertIn(ATTRIBUTION_NOT_RECORDED, page)
        self.assertEqual(page.count(ATTRIBUTION_NOT_RECORDED), 2)
        self.assertNotIn(LOGIN_CONTEXT_NOT_RECORDED, page)

    def test_labels_are_escaped_everywhere_they_are_displayed(self):
        label = "<script>alert(1)</script>"
        _sign_in(self.client, label=label, remember=True)
        self.add_adjustment_via_form(self.client)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", self.html())
        # A redisplayed sign-in form keeps the typed name, escaped as an attribute.
        page = _sign_in(self.client, label=label,
                        password="wrong-password").content.decode()
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertNotIn("<script>alert(1)</script>", page)

    def test_receipts_never_store_a_session_key_or_credential(self):
        _sign_in(self.client, label="Work laptop", remember=True)
        self.add_adjustment_via_form(self.client)
        session_key = self.client.session.session_key
        csrf = self.client.cookies[settings.CSRF_COOKIE_NAME].value
        session_cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        for receipt in self.receipts():
            for value in (session_key, csrf, session_cookie, OWNER_PASSWORD):
                self.assertNotIn(value, receipt.login_reference)
                self.assertNotIn(value, receipt.browser_label)
            uuid.UUID(receipt.login_reference)

    def test_past_attribution_is_immutable(self):
        _sign_in(self.client, label="Work laptop", remember=True)
        self.add_adjustment_via_form(self.client)
        receipt = self.receipts()[0]
        original_reference = receipt.login_reference
        original_label = receipt.browser_label

        _sign_in(self.client, label="Home desktop", remember=True)
        self.add_adjustment_via_form(self.client, hours="-1", note="Later login")

        receipt.refresh_from_db()
        self.assertEqual(receipt.login_reference, original_reference)
        self.assertEqual(receipt.browser_label, original_label)
        self.assertEqual(self.receipts()[1].browser_label, "Home desktop")

        receipt.browser_label = "Rewritten history"
        with self.assertRaises(WeekChangeReceiptImmutableError):
            receipt.save()
        receipt.refresh_from_db()
        with self.assertRaises(WeekChangeReceiptImmutableError):
            receipt.delete()
        self.assertEqual(WeekChangeReceipt.objects.filter(
            work_week=self.week).count(), 2)
        self.assertIn("Work laptop", self.html())


# --- the helpers themselves ---------------------------------------------------

class WeekIdentityHelperTests(TestCase):
    def test_new_login_reference_is_a_fresh_canonical_uuid(self):
        values = {new_login_reference() for _ in range(5)}
        self.assertEqual(len(values), 5)
        for value in values:
            self.assertEqual(str(uuid.UUID(value)), value)
            self.assertEqual(uuid.UUID(value).version, 4)

    def test_audit_reference_wording(self):
        class Row:
            def __init__(self, reference, label):
                self.login_reference = reference
                self.browser_label = label

        reference = new_login_reference()
        self.assertEqual(audit_reference(None), ATTRIBUTION_NOT_RECORDED)
        self.assertEqual(audit_reference(Row(reference, "Work laptop")),
                         f"Work laptop · login {_short(reference)}")
        self.assertEqual(audit_reference(Row(reference, "")),
                         f"login {_short(reference)} · no browser name")
        self.assertEqual(audit_reference(Row("", "Work laptop")),
                         "Work laptop · Login context not recorded")
        self.assertEqual(audit_reference(Row("", "")), LOGIN_CONTEXT_NOT_RECORDED)

    def test_two_references_of_the_same_label_are_distinguishable(self):
        class Row:
            def __init__(self, reference, label):
                self.login_reference = reference
                self.browser_label = label

        first, second = new_login_reference(), new_login_reference()
        self.assertNotEqual(audit_reference(Row(first, "Work laptop")),
                            audit_reference(Row(second, "Work laptop")))
