"""US Federal holiday calendar (advisory only — never modifies hours).

Controlling documents:
- M2_TICKET.md D-8: versioned multi-year calendar, advisory only.
- M0_SCOPE.md: "Federal holidays may be suggested but never automatically deducted."
- OPM reference: https://www.opm.gov/policy-data-oversight/pay-leave/federal-holidays/

This module provides observed (actual calendar) dates for US Federal holidays.
The owner sees a suggestion; the app never deducts hours automatically.
A missing calendar year produces a visible coverage warning.
"""

import datetime

# Observed US Federal holidays by year.
# Source: OPM schedule. "Observed" means the actual day off when the
# statutory date falls on a weekend (Friday for Saturday holidays,
# Monday for Sunday holidays).
#
# Years are added as needed. A missing year is a visible coverage warning,
# not a silent absence.
_HOLIDAYS: dict[int, list[tuple[datetime.date, str]]] = {
    2025: [
        (datetime.date(2025, 1, 1), "New Year's Day"),
        (datetime.date(2025, 1, 20), "Martin Luther King, Jr. Day"),
        (datetime.date(2025, 2, 17), "Washington's Birthday"),
        (datetime.date(2025, 5, 26), "Memorial Day"),
        (datetime.date(2025, 6, 19), "Juneteenth National Independence Day"),
        (datetime.date(2025, 7, 4), "Independence Day"),
        (datetime.date(2025, 9, 1), "Labor Day"),
        (datetime.date(2025, 10, 13), "Columbus Day"),
        (datetime.date(2025, 11, 11), "Veterans Day"),
        (datetime.date(2025, 11, 27), "Thanksgiving Day"),
        (datetime.date(2025, 12, 25), "Christmas Day"),
    ],
    2026: [
        (datetime.date(2026, 1, 1), "New Year's Day"),
        (datetime.date(2026, 1, 19), "Martin Luther King, Jr. Day"),
        (datetime.date(2026, 2, 16), "Washington's Birthday"),
        (datetime.date(2026, 5, 25), "Memorial Day"),
        (datetime.date(2026, 6, 19), "Juneteenth National Independence Day"),
        (datetime.date(2026, 7, 3), "Independence Day (observed)"),
        (datetime.date(2026, 9, 7), "Labor Day"),
        (datetime.date(2026, 10, 12), "Columbus Day"),
        (datetime.date(2026, 11, 11), "Veterans Day"),
        (datetime.date(2026, 11, 26), "Thanksgiving Day"),
        (datetime.date(2026, 12, 25), "Christmas Day"),
    ],
    2027: [
        (datetime.date(2027, 1, 1), "New Year's Day"),
        (datetime.date(2027, 1, 18), "Martin Luther King, Jr. Day"),
        (datetime.date(2027, 2, 15), "Washington's Birthday"),
        (datetime.date(2027, 5, 31), "Memorial Day"),
        (datetime.date(2027, 6, 18), "Juneteenth (observed)"),
        (datetime.date(2027, 7, 5), "Independence Day (observed)"),
        (datetime.date(2027, 9, 6), "Labor Day"),
        (datetime.date(2027, 10, 11), "Columbus Day"),
        (datetime.date(2027, 11, 11), "Veterans Day"),
        (datetime.date(2027, 11, 25), "Thanksgiving Day"),
        (datetime.date(2027, 12, 24), "Christmas Day (observed)"),
        (datetime.date(2027, 12, 31), "New Year\'s Day (observed)"),
    ],
}


def holidays_for_year(year):
    """Accepted data wins for a covered year; bundled data remains the fallback."""
    from .models import AcceptedHolidayCalendar
    cal = AcceptedHolidayCalendar.objects.first()
    if cal:
        entries = list(cal.entries.filter(year=year).values_list("date", "name"))
        if entries:
            return sorted(entries)
    return list(_HOLIDAYS.get(year, []))


def holidays_in_week(start, end):
    return [(day, name) for year in range(start.year, end.year + 1)
            for day, name in holidays_for_year(year) if start <= day <= end]


def year_has_holidays(year):
    return bool(holidays_for_year(year))


def available_years():
    from .models import AcceptedHoliday
    return sorted(set(_HOLIDAYS) | set(AcceptedHoliday.objects.values_list("year", flat=True)))
