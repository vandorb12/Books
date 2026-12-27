"""Synthetic coverage for the work-week help pilot."""
from datetime import date
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .invoices import add_allocation, create_draft
from .models import EffectiveRate, LegacyCoverage, WorkWeek
from .tests_m2_001 import _make_base, _make_owner
from .workweeks import confirm_week


class WeekGuideTests(TestCase):
    def setUp(self):
        _, self.customer, _, self.engagement = _make_base()
        self.week = WorkWeek.objects.create(
            engagement=self.engagement, service_start_date=date(2026, 9, 14),
            service_end_date=date(2026, 9, 18), baseline_hours=Decimal("40"))
        self.url = reverse("workweek_detail", args=[self.week.pk])
        self.client.force_login(_make_owner())

    def test_pending_read_only_with_fallback(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.url)
        self.assertContains(response, 'id="week-guide"')
        self.assertContains(response, 'Is the saved total right?')
        self.assertFalse(any(q["sql"].startswith(("UPDATE", "INSERT", "DELETE"))
                             for q in queries))
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_skip_and_zero(self):
        self.week.status = "skipped"
        self.week.save()
        self.assertContains(self.client.get(self.url), "Set aside")
        self.week.status = "needs_confirmation"
        self.week.baseline_hours = 0
        self.week.save()
        confirm_week(self.week, actor="owner")
        response = self.client.get(self.url)
        self.assertContains(response, "No hours to bill")
        self.assertNotContains(response, "Ready to bill")

    def test_legacy(self):
        confirm_week(self.week, actor="owner")
        LegacyCoverage.objects.create(week=self.week, is_reviewed=True)
        self.assertContains(self.client.get(self.url), "Already covered")

    def test_reservation_and_invoice(self):
        confirm_week(self.week, actor="owner")
        self.assertContains(self.client.get(self.url), "Ready for an invoice")
        EffectiveRate.objects.create(engagement=self.engagement,
            effective_from=date(2026, 9, 1), hourly_cents=10000)
        invoice = create_draft(self.customer)
        add_allocation(invoice, self.week)
        self.assertContains(self.client.get(self.url), "Reserved by a draft")
        # Test the other presentation states without fabricating issued records.
        from django.template.loader import render_to_string
        for status, replacement, message in [
            ("draft", 1, "Part of a correction"),
            ("submitted", None, "Check the linked invoice"),
        ]:
            html = render_to_string("core/_week_help.html", {
                "invoice_allocation": {"invoice": {
                    "status": status, "replacement_for_id": replacement}}})
            self.assertIn(message, html)


class ManualTests(TestCase):
    def test_manuals_private_read_only(self):
        url = reverse("help_center")
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(_make_owner())
        self.assertEqual(self.client.post(url).status_code, 405)
        with CaptureQueriesContext(connection) as queries:
            page = self.client.get(url)
        self.assertContains(page, "Books manuals")
        self.assertIn("no-store", page["Cache-Control"])
        self.assertFalse(any(q["sql"].startswith(("UPDATE", "INSERT", "DELETE"))
                             for q in queries))

    def test_links_inventory_and_offline_copy(self):
        from django.template.loader import render_to_string
        from .help_views import MANUALS, manual_sections
        from config.urls import urlpatterns
        sections = manual_sections()
        html = render_to_string("core/_manuals.html", {"sections": sections})
        offline = (MANUALS / "Books.html").read_text(encoding="utf8")
        self.assertIn(html, offline)
        for section in sections:
            anchor = section["anchor"]
            self.assertIn(f'href="#{anchor}"', html)
            self.assertEqual(html.count(f'id="{anchor}"'), 1)
        self.assertIn('id="hours"', html)
        for command in ("pct enter NEW_ID", "network review-restore",
                        "books verify-backup", "sessions_invalidated", "pct shutdown NEW_ID"):
            self.assertIn(command, html)
        for phrase in ("where did my hours go", "wrong receipt", "paid twice",
                       "needs recheck", "forgot password", "restore backup"):
            self.assertIn(phrase, html.lower())
        inventory = (MANUALS.parent / "m9/inventory.md").read_text(encoding="utf8")
        for route in urlpatterns:
            self.assertIn(f"\n{route.name} | `/{route.pattern}` |", inventory)
        root = MANUALS.parents[1]
        for path in (root / "templates").rglob("*.html"):
            self.assertIn(path.relative_to(root).as_posix() + " |", inventory)


class SharedGuideTests(TestCase):
    def test_builtin_server_backup_guidance_depends_only_on_server_os(self):
        from unittest.mock import patch
        self.client.force_login(_make_owner())
        for system, text in (("Linux", "/var/lib/books-ca"), ("Windows", "Windows host"),
                             ("Other", "where the server stores")):
            with self.settings(BOOKS_SERVE_MODE="builtin"), patch("platform.system", return_value=system):
                page = self.client.get(reverse("business_settings"))
                self.assertContains(page, text)
                self.assertContains(page, "/help/#certificates")
                self.assertContains(page, "whole-server backup", count=1)
        with self.settings(BOOKS_SERVE_MODE="proxy"):
            self.assertNotContains(self.client.get(reverse("business_settings")), "#certificates")

    def test_every_screen_has_a_manual_topic(self):
        from config.urls import urlpatterns
        from .help_views import manual_sections
        from .templatetags.page_help import PAGES
        separate = {
            "login", "logout", "legacy_pdf", "invoice_receipts_download",
            "receipt_download", "expense_receipt_download", "statement_import_download",
            "statement_reconciliation_evidence", "invoice_pdf_download", "workweek_detail",
            "workweek_confirm", "workweek_skip", "workweek_reopen",
            "workweek_add_adjustment", "workweek_correct",
        }
        self.assertEqual(set(PAGES), {u.name for u in urlpatterns} - separate)
        anchors = {s["anchor"] for s in manual_sections()}
        for route, guide in PAGES.items():
            self.assertIn(guide["anchor"], anchors, route)

    def test_signed_in_pages_and_sign_in_boundary(self):
        self.assertNotContains(self.client.get(reverse("login")), 'id="week-panel"')
        _make_base()
        self.client.force_login(_make_owner())
        from .templatetags.page_help import PAGES
        for route in ("home", "account_list", "client_create", "invoice_draft_list",
                      "workweek_pending_list", "payment_list", "expense_capture_list",
                      "statement_import_list", "reports", "journal", "help_center"):
            with self.subTest(route=route):
                page = self.client.get(reverse(route))
                self.assertContains(page, 'id="week-help"', count=1)
                self.assertContains(page, 'id="week-panel"', count=1)
                self.assertContains(page, '/help/#' + PAGES[route]["anchor"])

    def test_record_state_help(self):
        from django.template.loader import render_to_string
        from .templatetags.page_help import PAGES
        for route, data, expected in (
            ("invoice_detail", {"invoice": {"status": "finalized"}}, "Send the saved PDF"),
            ("invoice_detail", {"invoice": {"status": "submitted"}}, "Submission is recorded"),
            ("invoice_draft_detail", {"draft": {"pk": 1}, "step": "work"}, "Choose free weeks"),
            ("payment_detail", {"payment": {"status": "pending"}}, "Wait for the deposit"),
            ("payment_detail", {"payment": {"status": "received"}}, "Receipt confirmed"),
            ("payment_detail", {"payment": {"status": "reversed"}}, "receipt was reversed"),
            ("month_review_page", {"view": {"review": {"status": "needs_recheck"}}},
             "Facts changed"),
            ("month_review_page", {"view": {"review": {"status": "reviewed_current"}}},
             "decision still covers"),
            ("expense_review", {"capture": {"review_status": "needs_review"},
                                "preview_digest": "example"}, "Compare each line"),
        ):
            html = render_to_string("core/_page_help.html",
                                    {"guide": PAGES[route], "route": route, **data})
            self.assertIn(expected, html)
