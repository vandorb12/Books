import datetime as dt
from io import BytesIO
from unittest import mock
from django.test import TestCase
from django.urls import reverse
from .tests_m2_006 import _make_base, _make_confirmed_week, _make_owner
from . import holiday_calendar as hc


class HolidayIntegrationTest(TestCase):
    def test_decline_enable_accept_changes_actual_workweek_page(self):
        _, _, _, engagement, _ = _make_base()
        self.client.force_login(_make_owner())
        week = _make_confirmed_week(engagement, dt.date(2028, 1, 3))
        url = reverse("holiday_calendar_settings")
        self.assertContains(self.client.get(reverse("home")), "Choose holiday setup")
        with mock.patch.object(hc, "urlopen") as network:
            self.client.post(url, {"action": "decline-onboarding"})
            response = self.client.get(url)
            self.assertContains(response, "Enable manual OPM refresh")
            network.assert_not_called()
        self.client.post(url, {"action": "opm-accept-onboarding"})
        raw = b"BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nDTSTART;VALUE=DATE:20280103\nSUMMARY:Synthetic federal holiday\nEND:VEVENT\nEND:VCALENDAR"
        with mock.patch.object(hc, "urlopen", return_value=BytesIO(raw)):
            response = self.client.post(url, {"action": "fetch"})
            self.assertContains(response, "Added:")
        self.assertIsNone(hc.current_calendar())
        self.client.post(url, {"action": "accept"})
        self.assertContains(self.client.get(reverse("workweek_detail", args=[week.pk])), "Synthetic federal holiday")

    def test_year_boundary_uses_both_calendar_years(self):
        from .holidays import holidays_in_week
        hc.accept_calendar("opm", [(2028, dt.date(2028, 1, 1), "Synthetic new year")])
        dates = {day for day, _ in holidays_in_week(dt.date(2027, 12, 27), dt.date(2028, 1, 2))}
        self.assertIn(dt.date(2027, 12, 31), dates)
        self.assertIn(dt.date(2028, 1, 1), dates)
