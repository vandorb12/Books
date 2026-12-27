"""W8a — owner-controlled holiday calendar: OPM fetch / preview / accept (second-round F3).

Controlling documents: M2_TICKET.md D-8 + W8a, M2_SECOND_ROUND_REVIEW.md finding 3.

Behaviour (advisory only — NEVER modifies hours; M0_SCOPE.md):
- First-launch OPT-IN: no OPM request occurs before the owner explicitly accepts or
  declines onboarding (OpmFetchChoice). The app never fetches on page load and never
  schedules a background fetch.
- Manual refresh in settings: the owner clicks "Refresh from OPM". The fetched `.ics`
  is PARSED and shown as a PREVIEW with a diff against the current calendar. Nothing is
  persisted until the owner explicitly ACCEPTS.
- Accept: the accepted calendar (source, last successful refresh, entries) is persisted
  in AcceptedHolidayCalendar/AcceptedHoliday so it survives RESTART. Reject / fetch
  failure / malformed input PRESERVES the prior usable calendar (the accepted rows are
  left untouched).

The network call goes through `fetch_opm_preview`, which depends only on a tiny module-level
`http_get(url) -> bytes` hook, so tests can mock it with synthetic `.ics` text and no real
network access is needed. Advisory use: this data never auto-deducts hours.
"""

import datetime
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import (
    AcceptedHoliday,
    AcceptedHolidayCalendar,
    OpmFetchChoice,
    CALENDAR_SOURCES,
    CALENDAR_SOURCE_OPM,
    OPM_CHOICES,
    OPM_CHOICE_PENDING,
    OPM_CHOICE_ACCEPTED,
    OPM_CHOICE_DECLINED,
)


# Advisory reference endpoint (no request is made unless the owner clicks Refresh).
OPM_ICS_URL = "https://www.opm.gov/policy-data-oversight/pay-leave/federal-holidays/holidays.ics"
OPM_FETCH_TIMEOUT_SECONDS = 10
OPM_MAX_ICS_BYTES = 2 * 1024 * 1024


class IcsParseError(ValidationError):
    """Raised when fetched calendar data is malformed / unusable."""


def _parse_ics_date(value: str) -> datetime.date | None:
    value = (value or "").strip().upper()
    if not value:
        return None
    # Pure DATE form: 20271224
    if len(value) == 8 and value.isdigit():
        try:
            return datetime.datetime.strptime(value, "%Y%m%d").date()
        except ValueError:
            return None
    for fmt in ("%Y%m%dT%H%M%SZ", "%Y%m%dT%H%M%S", "%Y%m%d %H%M%S"):
        try:
            return datetime.datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    # RFC5322 / iCal DATETIME with 'Z' or explicit offset.
    try:
        dt = parsedate_to_datetime(value)
        if dt is not None:
            return dt.date()
    except Exception:
        pass
    return None


def _unfold(lines):
    """Re-join RFC5545 folded continuation lines (leading space/tab)."""
    out = []
    for ln in lines:
        if ln[:1] in (" ", "\t") and out:
            out[-1] += ln[1:]
        else:
            out.append(ln)
    return out


def parse_ics(text: str) -> list[tuple[int, datetime.date, str]]:
    """Validate the whole iCalendar before allowing any replacement."""
    if not isinstance(text, str):
        raise IcsParseError("No calendar data received.")
    lines = [line for line in _unfold(text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")) if line.strip()]
    if not lines or lines[0].upper() != "BEGIN:VCALENDAR" or lines[-1].upper() != "END:VCALENDAR":
        raise IcsParseError("The response is not a complete iCalendar file.")
    stack, entries = [], []
    current = None
    version = False
    for line in lines:
        if ":" not in line:
            raise IcsParseError("The calendar contains an invalid property.")
        key, value = line.split(":", 1)
        prop = key.split(";", 1)[0].upper()
        if prop == "BEGIN":
            component = value.upper()
            if component == "VEVENT":
                if stack != ["VCALENDAR"] or current is not None:
                    raise IcsParseError("The calendar contains nested holiday events.")
                current = {}
            stack.append(component)
        elif prop == "END":
            if not stack or stack.pop() != value.upper():
                raise IcsParseError("The calendar contains an incomplete component.")
            if value.upper() == "VEVENT":
                date = _parse_ics_date(current.get("DTSTART", ""))
                name = current.get("SUMMARY", "").replace("\\n", " ").replace("\\N", " ").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\").strip()
                if date is None or not name or len(name) > 300 or not 2000 <= date.year <= 3000:
                    raise IcsParseError("A holiday has an invalid date or name. No calendar changes were made.")
                if any(key in current for key in ("RRULE", "RDATE", "EXDATE")):
                    raise IcsParseError("Recurring calendar rules require review; this download was not applied.")
                entries.append((date.year, date, name))
                current = None
        elif stack == ["VCALENDAR"] and prop == "VERSION":
            version = value.strip() == "2.0"
        elif stack == ["VCALENDAR", "VEVENT"]:
            if prop in ("DTSTART", "SUMMARY") and prop in current:
                raise IcsParseError("A holiday contains duplicate date or name properties.")
            current[prop] = value
    if stack or current is not None or not version or not entries:
        raise IcsParseError("The calendar is incomplete or contains no usable holidays.")
    return sorted(set(entries))


# --- First-launch opt-in ------------------------------------------------------

class OpmFetchChoiceError(ValidationError):
    """Domain error for onboarding choice handling."""


def get_or_create_fetch_choice(choice: str | None = None) -> OpmFetchChoice:
    obj, _created = OpmFetchChoice.objects.get_or_create(_singleton=1)
    if choice is not None and obj.choice != choice:
        obj.choice = choice
        obj.chosen_at = timezone.now()
        obj.save(update_fields=["choice", "chosen_at"])
    return obj


def onboarding_accepted() -> bool:
    """True only when the owner has EXPLICITLY accepted OPM fetching.

    A mere pending row (auto-created so the settings page can render) is not a
    choice, so no fetch occurs before an explicit accept — W8a boundary.
    """
    obj = OpmFetchChoice.objects.first()
    return bool(obj and obj.choice == OPM_CHOICE_ACCEPTED)


# --- Fetch (mockable network hook) --------------------------------------------

def http_get(url: str) -> bytes:
    """Fetch the fixed OPM calendar on an explicit owner action only."""
    if url != OPM_ICS_URL:
        raise IcsParseError("The holiday calendar source is not the configured OPM download.")
    request = Request(url, headers={"Accept": "text/calendar"})
    try:
        with urlopen(request, timeout=OPM_FETCH_TIMEOUT_SECONDS) as response:
            data = response.read(OPM_MAX_ICS_BYTES + 1)
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        raise IcsParseError("Could not reach OPM. The current holiday calendar is unchanged.") from exc
    if len(data) > OPM_MAX_ICS_BYTES:
        raise IcsParseError("OPM's holiday calendar is too large. The current calendar is unchanged.")
    return data


def fetch_opm_preview() -> dict:
    """Owner-triggered manual refresh: fetch + parse the OPM calendar as a PREVIEW only.

    Persists NOTHING — returns parsed entries for diff/preview. Raises IcsParseError on
    malformed input; the prior accepted calendar is left untouched (failure preservation).
    Requires an ACCEPTED first-launch choice before any request is made (W8a boundary: no
    fetch before explicit owner action, and none on page load / schedule).
    """
    if not onboarding_accepted():
        raise OpmFetchChoiceError(
            "First confirm whether to fetch holidays from OPM. No request is made until you choose."
        )
    raw = http_get(OPM_ICS_URL)
    try:
        text = raw.decode("utf-8-sig") if isinstance(raw, (bytes, bytearray)) else str(raw)
    except UnicodeDecodeError as error:
        raise IcsParseError("The downloaded calendar is not valid UTF-8.") from error
    entries = parse_ics(text)
    return {"source": CALENDAR_SOURCE_OPM, "entries": entries}


# --- Accepted calendar (persistence / restart) --------------------------------

def current_calendar() -> AcceptedHolidayCalendar | None:
    return AcceptedHolidayCalendar.objects.order_by("-updated_at").first()


def calendar_years(cal) -> list[int]:
    if cal is None:
        return []
    return sorted({e.year for e in cal.entries.all()})


@transaction.atomic
def accept_calendar(
    source: str, entries: list[tuple[int, datetime.date, str]]
) -> AcceptedHolidayCalendar:
    """Persist the accepted calendar (atomically replaces any prior accepted rows)."""
    if not entries:
        raise ValidationError("No holiday entries to accept.")
    cal = AcceptedHolidayCalendar.objects.first()
    if cal is None:
        cal = AcceptedHolidayCalendar(source=source)
    else:
        cal.source = source
    now = timezone.now()
    cal.last_successful_refresh = now
    cal.accepted_at = now
    cal.save()
    # Preserve previously accepted years not covered by this download.
    years = {year for year, _, _ in entries}
    AcceptedHoliday.objects.filter(calendar=cal, year__in=years).delete()
    for year, date, name in entries:
        AcceptedHoliday.objects.create(calendar=cal, year=year, date=date, name=name)
    return cal


def reject_calendar() -> None:
    """Reject a preview: preserve the prior usable calendar (accepted rows untouched)."""
    return None


def calendar_diff(entries):
    from .holidays import holidays_for_year
    years = {year for year, _, _ in entries}
    old = {(date, name) for year in years for date, name in holidays_for_year(year)}
    new = {(date, name) for _, date, name in entries}
    return {"added": sorted(new - old), "removed": sorted(old - new)}
