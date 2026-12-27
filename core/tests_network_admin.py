"""Focused tests for M12-010 browser approval or denial of pending pairs.

Covers DEC-NET-004 (approve/deny through an already approved route),
DEC-NET-005 (the revocable web grant and password reentry) and the
PERMISSIONS.md network-administration rules. ``exchange`` is mocked in
every test: no socket is opened and no real operator backend is contacted.
Use the native routes and shared layout.
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.middleware.csrf import get_token
from django.test import Client, RequestFactory, TestCase, override_settings

STATUS = {
    "policy": "personal",
    "web": True,
    "revision": "rev-21",
    "pending": [{"interface": "wg0", "subnet": "10.8.0.0/24"}],
    "approved": [{"interface": "eth0", "subnet": "192.168.1.0/24"}],
    "denied": [{"interface": "wg1", "subnet": "10.9.0.0/24"}],
}

PENDING_PAIR = {"interface": "wg0", "subnet": "10.8.0.0/24"}


@override_settings(ROOT_URLCONF="config.native_urls", BOOKS_SERVE_MODE="builtin")
class NetworkAdminTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("owner", password="sentry-horse-7")
        self.client.force_login(self.owner)

    def _status(self, **changes):
        return dict(STATUS, **changes)

    def _get(self, status=None, **meta):
        with patch("core.network_client.exchange", return_value=status or self._status()) as exchange:
            response = self.client.get("/network/", secure=True, **meta)
        return response, exchange

    def _post(self, action="approve", interface="wg0", subnet="10.8.0.0/24",
              revision="rev-21", password="sentry-horse-7", status=None,
              send_error=None, csrf=True, **meta):
        fresh = status or self._status()
        sent = []

        def fake(message):
            sent.append(dict(message))
            if message["action"] != "status" and send_error is not None:
                raise send_error
            return fresh

        data = {"action": action, "interface": interface, "subnet": subnet,
                "revision": revision, "password": password}
        if csrf:
            token = get_token(RequestFactory().get("/network/"))
            self.client.cookies["csrftoken"] = token
            data["csrfmiddlewaretoken"] = token
        with patch("core.network_client.exchange", side_effect=fake):
            response = self.client.post("/network/", data, secure=True, **meta)
        return response, sent

    def _body(self, response):
        return response.content.decode()

    # --- access guards -----------------------------------------------------

    def test_anonymous_visitors_are_sent_to_sign_in(self):
        self.client.logout()
        with patch("core.network_client.exchange") as exchange:
            response = self.client.get("/network/", secure=True)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])
        exchange.assert_not_called()

    def test_a_proxy_installation_denies_before_any_exchange(self):
        with self.settings(BOOKS_SERVE_MODE="proxy"):
            response, exchange = self._get()
        self.assertEqual(response.status_code, 403)
        self.assertIn("built-in", self._body(response))
        exchange.assert_not_called()

    def test_plain_http_is_denied(self):
        with patch("core.network_client.exchange") as exchange:
            response = self.client.get("/network/")
        self.assertEqual(response.status_code, 403)
        exchange.assert_not_called()

    def test_a_forwarded_ip_is_denied(self):
        response, exchange = self._get(HTTP_X_FORWARDED_FOR="10.0.0.5")
        self.assertEqual(response.status_code, 403)
        exchange.assert_not_called()

    def test_a_second_active_account_breaks_the_sole_owner_guard(self):
        get_user_model().objects.create_user("second", password="other-pass-9")
        response, exchange = self._get()
        self.assertEqual(response.status_code, 403)
        self.assertIn("single active owner", self._body(response))
        exchange.assert_not_called()

    def test_another_sole_username_is_not_the_paired_owner(self):
        self.owner.username = "different"
        self.owner.save()
        response, exchange = self._get()
        self.assertEqual(response.status_code, 403)
        exchange.assert_not_called()

    def test_an_inactive_owner_is_denied(self):
        self.owner.is_active = False
        self.owner.save()
        with patch("core.network_client.exchange") as exchange:
            response = self.client.get("/network/", secure=True)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])
        exchange.assert_not_called()

    # --- the web grant and status -------------------------------------------

    def test_the_web_grant_is_required_even_for_the_owner(self):
        response, _ = self._get(status=self._status(web=False))
        self.assertEqual(response.status_code, 403)
        self.assertIn("console menu", self._body(response))
        self.assertNotIn("10.8.0.0/24", self._body(response))

    def test_a_status_failure_shows_safe_guidance_without_a_form(self):
        with patch("core.network_client.exchange", side_effect=OSError("socket closed")):
            response = self.client.get("/network/", secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Network decision unavailable", self._body(response))
        self.assertNotIn('name="action"', self._body(response))

    def test_the_page_lists_pending_approved_and_denied_pairs(self):
        response, _ = self._get()
        self.assertEqual(response.status_code, 200)
        body = self._body(response)
        self.assertIn("wg0 · 10.8.0.0/24", body)
        self.assertIn("eth0 · 192.168.1.0/24", body)
        self.assertIn("wg1 · 10.9.0.0/24", body)
        self.assertIn("personal", body)

    # --- consequential decisions ---------------------------------------------

    def test_approve_sends_only_the_permitted_message_and_redirects(self):
        response, sent = self._post(action="approve")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/network/")
        decisions = [m for m in sent if m["action"] != "status"]
        self.assertEqual(decisions, [{
            "action": "approve", "peer": "127.0.0.1", "local": "testserver",
            "interface": "wg0", "subnet": "10.8.0.0/24", "revision": "rev-21",
        }])

    def test_deny_uses_the_same_message_shape(self):
        response, sent = self._post(action="deny")
        self.assertEqual(response.status_code, 302)
        decisions = [m for m in sent if m["action"] != "status"]
        self.assertEqual(decisions[0]["action"], "deny")
        self.assertEqual(decisions[0]["subnet"], "10.8.0.0/24")

    def test_a_stale_revision_sends_no_decision(self):
        response, sent = self._post(status=self._status(revision="rev-22"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("Nothing was sent", self._body(response))
        self.assertEqual([m for m in sent if m["action"] != "status"], [])

    def test_a_pair_no_longer_pending_sends_no_decision(self):
        response, sent = self._post(status=self._status(pending=[]))
        self.assertEqual(response.status_code, 200)
        self.assertIn("Nothing was sent", self._body(response))
        self.assertEqual([m for m in sent if m["action"] != "status"], [])

    def test_a_withdrawn_web_grant_blocks_a_pending_submission(self):
        response, sent = self._post(status=self._status(web=False))
        self.assertEqual(response.status_code, 403)
        self.assertEqual([m for m in sent if m["action"] != "status"], [])

    def test_password_reentry_is_required_before_any_exchange(self):
        response, sent = self._post(password="wrong-password")
        self.assertEqual(response.status_code, 403)
        self.assertIn("Password confirmation failed", self._body(response))
        self.assertEqual(sent, [])
        self.assertNotIn("wrong-password", self._body(response))

    def test_missing_csrf_is_rejected(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        with patch("core.network_client.exchange") as exchange:
            response = client.post("/network/", {"action": "approve", "interface": "wg0",
                                                  "subnet": "10.8.0.0/24", "revision": "rev-21",
                                                  "password": "sentry-horse-7"}, secure=True, HTTP_ORIGIN="https://testserver")
        self.assertEqual(response.status_code, 403)
        exchange.assert_not_called()

    def test_a_csrf_protected_submission_succeeds(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        token = get_token(RequestFactory().get("/network/"))
        client.cookies["csrftoken"] = token
        sent = []

        def fake(message):
            sent.append(dict(message))
            return self._status()

        data = {"action": "approve", "interface": "wg0", "subnet": "10.8.0.0/24",
                "revision": "rev-21", "password": "sentry-horse-7",
                "csrfmiddlewaretoken": token}
        with patch("core.network_client.exchange", side_effect=fake):
            response = client.post("/network/", data, secure=True,
                                   HTTP_REFERER="https://testserver/network/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual([m for m in sent if m["action"] == "approve"], [
            {"action": "approve", "peer": "127.0.0.1", "local": "testserver",
             "interface": "wg0", "subnet": "10.8.0.0/24", "revision": "rev-21"}])

    def test_only_approve_or_deny_are_accepted(self):
        response, sent = self._post(action="enable-grant")
        self.assertEqual(response.status_code, 400)
        self.assertIn("Unknown request", self._body(response))
        self.assertEqual(sent, [])

    def test_a_send_failure_reports_unavailable_without_success(self):
        response, sent = self._post(send_error=ValueError("operator refused"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("Network decision unavailable", self._body(response))
        self.assertNotIn("operator refused", self._body(response))
        self.assertEqual(len([m for m in sent if m["action"] == "approve"]), 1)
