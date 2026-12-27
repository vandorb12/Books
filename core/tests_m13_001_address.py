"""M13-001 address-choice extension tests under DEC-NET-013 (DEC-NET-001/002).

Synthetic isolated data only (AGENTS.md / INFRA-001). Covers the optional
Friendly name / Custom domain guidance inside the network_notice step:
configured name, missing name, untrusted requests, Personal and Managed
policy, skip and revisit, copyable A/AAAA records, Pi-hole guidance and
troubleshooting. Verifies the IP default stays, the name link carries no
credentials or tokens and opens only as a deliberate new tab, nothing
redirects or records a preference, and no network mutator appears.
No TLS, network backend or schema change is involved.
"""
from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse

from .models import BookSetup, BookSetupStep
from .tests_m13_001 import GuideBase, STATUS

V4 = "192.168.1.20"
V6 = "fd00::1234"
NAME = "books.example.test"
NAMED_HOSTS = [V4, f"[{V6}]", NAME]
CHOICE = "Friendly name or custom domain (optional)"


@override_settings(BOOKS_SERVE_MODE="builtin", SECURE_PROXY_SSL_HEADER=None,
                   ALLOWED_HOSTS=list(NAMED_HOSTS))
class AddressChoiceTests(GuideBase):
    """Built-in HTTPS offers the optional name choice; the IP default stands."""

    def setUp(self):
        super().setUp()
        self._setup_row(stage=BookSetup.STAGE_IN_PROGRESS)

    def _get(self, hosts=None, mode="builtin", secure=True, host=V4,
             status=None, **extra):
        settings = {"BOOKS_SERVE_MODE": mode}
        if hosts is not None:
            settings["ALLOWED_HOSTS"] = list(hosts)
        with self.settings(**settings):
            with patch("core.network_client.exchange",
                       return_value=dict(status or STATUS)):
                return self.client.get(reverse("book_setup"),
                                       secure=secure, HTTP_HOST=host, **extra)

    def _post(self, action, revision, **data):
        return self.client.post(reverse("book_setup"),
                                {"action": action, "revision": revision, **data},
                                secure=True, HTTP_HOST=V4)

    def test_configured_name_shows_copyable_records_and_guidance(self):
        page = self._get()
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, CHOICE)
        self.assertContains(page, f"<code>{NAME} A {V4}</code>", html=True)
        self.assertContains(page, f"<code>{NAME} AAAA {V6}</code>", html=True)
        self.assertContains(page, "Pi-hole")
        self.assertContains(page, "Local DNS records")
        self.assertContains(page, "Friendly name")
        self.assertContains(page, "If the name does not resolve")
        # The IP default and the DHCP advice stay in front.
        self.assertContains(page, "Keep using IP addresses")
        self.assertContains(page, "reserving this IP address for Books in your router")

    def test_local_name_requires_discovery_instead_of_dns_records(self):
        page = self._get(hosts=[V4, "books.local"])
        self.assertContains(page, "Avahi")
        self.assertNotContains(page, "Pi-hole")
        self.assertNotContains(page, "books.local A ")
        self.assertContains(page, 'href="https://books.local/"')

    def test_an_ipv6_only_installation_copies_an_aaaa_record(self):
        page = self._get(hosts=[f"[{V6}]", NAME], host=f"[{V6}]")
        self.assertContains(page, f"<code>{NAME} AAAA {V6}</code>", html=True)
        self.assertNotContains(page, V4)

    def test_using_the_verified_name_offers_the_bookmark_without_a_redirect(self):
        page = self._get(host=NAME)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("Location", page)  # nothing sends the browser to the name
        self.assertContains(page, "already reaches Books by the name")
        self.assertContains(page, "Bookmark this address")
        self.assertContains(page, "Keep the IP address as a fallback")
        self.assertNotContains(page, "ready to copy")  # records only when not yet using it

    def test_missing_name_explains_the_console_steps_instead(self):
        page = self._get(hosts=[V4, f"[{V6}]"])
        self.assertContains(page, CHOICE)
        self.assertContains(page, "No name is set on this installation yet")
        self.assertContains(page, "console")
        self.assertNotContains(page, "Pi-hole")
        self.assertNotContains(page, "<code>")

    def test_the_test_link_is_the_configured_url_with_no_tokens(self):
        body = self._get().content.decode()
        self.assertIn(f'<a rel="noreferrer noopener" target="_blank" href="https://{NAME}/">',
                      body)
        # A plain address in a deliberate new tab: no query, no credentials,
        # and no form posts anything to the name.
        self.assertNotIn(f"https://{NAME}/?", body)
        self.assertNotIn(f'action="https://{NAME}', body)

    def test_plain_http_or_a_spoofed_forwarded_header_shows_no_name_guidance(self):
        page = self._get(secure=False, HTTP_X_FORWARDED_PROTO="https")
        self.assertNotContains(page, CHOICE)
        self.assertContains(page, "Live network status unavailable")
        self.assertContains(page, "Continue")  # the guide still proceeds on the IP route

    def test_a_proxy_installation_shows_no_name_guidance(self):
        page = self._get(mode="proxy")
        self.assertNotContains(page, CHOICE)
        self.assertContains(page, "Network settings stay with your server operator")

    def test_personal_and_managed_policy_both_show_the_optional_choice(self):
        for policy in ("personal", "managed"):
            with self.subTest(policy=policy):
                page = self._get(status=dict(STATUS, policy=policy))
                self.assertContains(page,
                                    f"Network administration on this installation: "
                                    f"{policy.title()}")
                self.assertContains(page, CHOICE)
                self.assertContains(page, "This choice is optional")

    def test_the_choice_offers_no_network_mutator(self):
        page = self._get()
        self.assertNotContains(page, "<select")
        for action in ("policy", "approve", "deny", "network", "name", "address"):
            self.assertNotContains(page, f'value="{action}"')
        self.assertNotContains(page, "/network/")
        self.assertNotContains(page, 'type="password"')
        self.assertNotContains(page, 'type="text"')  # no field to type a new name

    def test_reading_the_choice_writes_nothing_and_records_no_preference(self):
        setup = BookSetup.objects.get()
        self._no_writes(lambda: self._get())
        self._no_writes(lambda: self._get(host=NAME))
        setup.refresh_from_db()
        self.assertEqual(setup.revision, 0)
        self.assertEqual(BookSetupStep.objects.count(), 0)

    def test_skipping_the_choice_saves_the_step_once_and_revisit_shows_it_again(self):
        setup = BookSetup.objects.get()
        self.assertRedirects(self._post("continue", setup.revision), reverse("book_setup"))
        self.assertEqual(BookSetupStep.objects.count(), 1)
        setup.refresh_from_db()
        self.assertRedirects(self._post("back", setup.revision), reverse("book_setup"))
        page = self._get()
        self.assertContains(page, CHOICE)
        self.assertContains(page, "Your Books address and who controls it")
        self.assertContains(page, "saved")  # the checklist still shows the saved step
        # Revisiting never duplicates the marker or writes an address choice.
        self.assertEqual(BookSetupStep.objects.count(), 1)
        setup.refresh_from_db()
        self.assertEqual(setup.current_step, "network_notice")
