"""Exercise rendered browser controls across stale and misplaced forms."""
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser

from django.test import TestCase
from django.urls import reverse

from .models import WorkWeek
from .tests_m2_001 import _make_base, _make_owner


class HoursFields(HTMLParser):
    def __init__(self, response):
        super().__init__()
        self.data = {}
        self.hours = False
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "form":
            self.hours = attributes.get("id") == "week-hours-form"
        if self.hours and tag == "input" and attributes.get("type") == "hidden":
            self.data[attributes["name"]] = attributes.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self.hours = False


class RenderedWeekIntegrityTests(TestCase):
    def setUp(self):
        _, _, _, engagement = _make_base()
        self.client.force_login(_make_owner())
        self.a, self.b = [
            WorkWeek.objects.create(engagement=engagement,
                                    service_start_date=date(2026, 9, start),
                                    service_end_date=date(2026, 9, start + 4),
                                    baseline_hours=Decimal("40"))
            for start in (14, 21)
        ]

    def fields(self):
        response = self.client.get(reverse("workweek_detail", args=[self.a.pk]))
        result = HoursFields(response).data
        self.assertIn("submission_id", result)
        return result

    def save(self, fields, hours="-2"):
        return self.client.post(reverse("workweek_add_adjustment", args=[self.a.pk]), {
            **fields, "hours": hours, "category": "Vacation",
            "service_date": "2026-09-15", "note": "Synthetic entry",
        })

    def test_revision_cannot_be_advanced_by_editing_the_field(self):
        old = self.fields()
        self.save(self.fields())
        self.save(dict(old, expected_revision="2"))
        self.a.refresh_from_db()
        self.assertEqual((self.a.revision, self.a.effective_hours), (2, Decimal("38")))

    def test_form_for_one_week_cannot_confirm_another(self):
        self.client.post(reverse("workweek_confirm", args=[self.b.pk]), self.fields())
        self.b.refresh_from_db()
        self.assertEqual((self.b.revision, self.b.status), (1, "needs_confirmation"))

    def test_validation_cannot_make_a_stale_submission_current(self):
        old = self.fields()
        self.save(self.fields())
        rejected = self.save(old, "typo")
        if rejected.status_code == 200:
            # A replacement form must not silently attach these stale inputs
            # to the competing edit's revision.
            retry = HoursFields(rejected).data
            if retry:
                self.save(retry)
        else:
            self.assertEqual(rejected.status_code, 409)
            self.assertContains(rejected, "typo", status_code=409)
        self.a.refresh_from_db()
        self.assertEqual((self.a.revision, self.a.effective_hours), (2, Decimal("38")))
