"""M13-004 slice B: the first expected week and the reminder review (step 5).

Controlling documents: ONBOARDING_ROADMAP.md step 5 and §Save and recovery
rules, DEC-ONBOARD-006, M13_TICKETS.md 004, and the accepted M10 weekly
contract in core/workweeks.py (Monday-Sunday weeks, the standard 8 h
Monday-Friday / 40 h schedule, and the configured confirmation and follow-up
reminders on Business). This step depends on slice A: it reads the client
step's saved marker through core/onboarding_customer.saved_customer_reference
and revalidates the engagement, client, service and current effective rate
ids before any dependent work.

- The Monday is reviewed with the existing EngagementFirstWeekForm rule
  (core/forms.py); the guide adds no new scheduling rule, and the standard
  week shape and hours come from core/workweeks.py alone.
- The reviewable first week comes from the existing eligibility contract
  (workweeks.eligible_weeks_for_engagement / materialize_eligible_weeks):
  idempotent, existing weeks reused rather than duplicated, Needs
  Confirmation only. A Monday that is not due yet creates no week row and
  the page explains when review opens. Nothing here confirms hours, and no
  other engagement is touched.
- Reminder days, times and the time zone are shown read-only from the saved
  Business settings together with the next upcoming reminder; the guide
  never edits them. The existing Business settings page stays the only
  change path (DEC-WORK schedule stays owner-configured).
- If the client step was skipped or unsaved, this step creates nothing:
  no client, engagement, week or confirmation row.
- A re-saved client step naming a different engagement invalidates this
  step's saved progress marker only (invalidate_stale_dependents). Saved
  facts — engagements, work weeks and rate history — are previous facts and
  stay exactly as they are (rule 5).
- Everything is saved inside the wizard's atomic transaction under the
  stored progress revision, so a stale or repeated submission writes
  nothing twice (PERMISSIONS.md submission rule).
"""
import datetime

from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from . import onboarding_customer
from .forms import EngagementFirstWeekForm
from .models import BookSetup, BookSetupStep, EffectiveRate, Engagement, WorkWeek
from .onboarding_customer import _money
from .workweeks import (PACIFIC, confirmation_due, latest_due_week,
                        _create_batch, next_confirmation,
                        standard_weekly_hours)

STEP_KEY = "first_week"

# POST fields this step owns (checked by the wizard's arrival guard).
WEEK_FIELDS = ("first_expected_week_start",)

INSTANT_FORMAT = "%a %b %d, %Y at %I:%M %p %Z"


class SetupWeekForm(EngagementFirstWeekForm):
    """Step 5's Monday review: the existing reviewed first-Monday form and
    its unchanged Monday validation, reused instead of re-invented."""

    def clean_first_expected_week_start(self):
        from django.core.exceptions import ValidationError
        monday = super().clean_first_expected_week_start()
        if monday > datetime.date.max - datetime.timedelta(days=14):
            raise ValidationError("Choose a Monday with room for the following week's reminder.")
        return monday


def suggested_monday():
    """The current week's Monday — the usual first week for a new book."""
    today = timezone.localdate()
    return today - datetime.timedelta(days=today.weekday())


def resolve_saved_engagement(setup):
    """Revalidate the client step's saved engagement, client, service and
    current effective rate ids. Returns (engagement, rate, problem):
    ``problem`` is "no_customer" when the client step is skipped or unsaved,
    "stale" when a saved reference no longer resolves to an active
    engagement with a current rate, and None when dependent work is safe.
    """
    reference = onboarding_customer.saved_customer_reference(setup)
    if not reference:
        return None, None, "no_customer"
    engagement = Engagement.objects.filter(
        pk=reference.get("engagement_id"), is_active=True).select_related(
        "client", "service").first()
    if (engagement is None
            or engagement.client_id != reference.get("client_id")
            or engagement.service_id != reference.get("service_id")
            or not engagement.client.is_active
            or engagement.service is None or not engagement.service.is_active):
        return None, None, "stale"
    rate = EffectiveRate.objects.filter(pk=reference.get("rate_id"),
                                        is_current=True,
                                        engagement=engagement).first()
    if rate is None:
        return None, None, "stale"
    return engagement, rate, None


def week_step_form(data, business, setup):
    """Prefill from the engagement's saved first Monday when it is still a
    valid Monday; otherwise suggest the current week's Monday. Building the
    form reads only; it saves nothing."""
    engagement, _, _ = resolve_saved_engagement(setup)
    initial = {}
    if (engagement is not None and engagement.first_expected_week_start is not None
            and engagement.first_expected_week_start.weekday() == 0):
        initial["first_expected_week_start"] = engagement.first_expected_week_start
    else:
        initial["first_expected_week_start"] = suggested_monday()
    return SetupWeekForm(data, initial=initial)


def apply_week_step(business, form):
    """Save the reviewed Monday and leave the first due week for confirmation
    through the existing eligibility contract. Runs inside the wizard's
    atomic transaction: any refusal here writes nothing at all."""
    from .onboarding import SetupRefused

    setup = BookSetup.objects.filter(business=business).first()
    engagement, rate, problem = resolve_saved_engagement(setup)
    if problem == "no_customer":
        raise SetupRefused(
            409, "No client has been saved for this book, so Books has "
                 "nothing to schedule. Nothing was saved.")
    if problem == "stale":
        raise SetupRefused(
            409, "The saved client, service or rate no longer matches an "
                 "active engagement with a current rate. Books did not "
                 "schedule a week. Use Back to review the client step.")
    monday = form.cleaned_data["first_expected_week_start"]
    previous = engagement.first_expected_week_start
    if form.data.get("previous_start") != (previous.isoformat() if previous else ""):
        raise SetupRefused(409, "The first Monday changed on another page. Review the current date and try again.")
    engagement.first_expected_week_start = monday
    engagement.save(update_fields=["first_expected_week_start", "updated_at"])
    # Materialize just the reviewed Monday. The ordinary work queue
    # handles any intervening dates using the existing eligibility rules.
    if monday <= latest_due_week(business, timezone.now()):
        _create_batch(engagement, [monday])
    return {"engagement_id": engagement.pk, "client_id": engagement.client_id,
            "service_id": engagement.service_id, "rate_id": rate.pk,
            "first_expected_week_start": monday.isoformat()}


def invalidate_stale_dependents(setup, step_key, reference):
    """A re-saved client step naming a different engagement invalidates this
    step's saved progress so the guide asks again. Only the stale progress
    marker is dropped: engagements, work weeks and rate history are previous
    facts and stay exactly as they are (rule 5)."""
    if step_key != onboarding_customer.STEP_KEY:
        return
    marker = BookSetupStep.objects.filter(
        setup=setup, key=STEP_KEY, status=BookSetupStep.STATUS_SAVED).first()
    if marker is None:
        return
    data = marker.data if isinstance(marker.data, dict) else {}
    if any(data.get(k) != reference.get(k) for k in ("engagement_id", "rate_id")):
        marker.delete()


def reminder_review(business, now):
    """Read-only reminder review: the saved primary and follow-up schedule,
    the displayed time zone and the next upcoming prompt. Nothing here
    edits a setting; changes go through the existing Business settings page."""
    return {
        "primary_day": business.get_confirmation_weekday_display(),
        "primary_time": f"{business.confirmation_time:%H:%M}",
        "followup_day": business.get_followup_weekday_display(),
        "followup_time": f"{business.followup_time:%H:%M}",
        "timezone_name": settings.TIME_ZONE,
        "next_reminder": next_confirmation(business, now).strftime(INSTANT_FORMAT),
        "settings_url": reverse("business_settings"),
    }


def first_week_preview(business, engagement, now):
    """How the first scheduled week stands under the existing rules: the
    Monday-Sunday span, whether it is reviewable yet, when review opens
    otherwise, and the existing week row to open directly."""
    monday = engagement.first_expected_week_start or suggested_monday()
    week = WorkWeek.objects.filter(engagement=engagement,
                                   service_start_date=monday).first()
    return {"start": monday, "end": monday + datetime.timedelta(days=6),
            "previous_start": (engagement.first_expected_week_start.isoformat()
                               if engagement.first_expected_week_start else ""),
            "status": week.get_status_display() if week else "",
            "reviewable": monday <= latest_due_week(business, now),
            "opens_at": confirmation_due(business, monday).astimezone(PACIFIC)
                        .strftime(INSTANT_FORMAT),
            "week_url": (reverse("workweek_detail", kwargs={"pk": week.pk})
                         if week is not None else None)}


def wizard_context(business, setup):
    """Read-only context for the step page: the revalidated saved records,
    the first-week state and the reminder review. Builds nothing and writes
    nothing."""
    engagement, rate, problem = resolve_saved_engagement(setup)
    now = timezone.now()
    marker = BookSetupStep.objects.filter(setup=setup, key=STEP_KEY).first()
    context = {"problem": problem,
               "saved": marker is not None and marker.status == BookSetupStep.STATUS_SAVED,
               "skipped": marker is not None and marker.status == BookSetupStep.STATUS_SKIPPED,
               "reminders": reminder_review(business, now),
               "standard_hours": f"{standard_weekly_hours():g}",
               "calendar_url": reverse("work_calendar"),
               "pending_url": reverse("workweek_pending_list")}
    if engagement is not None:
        context["engagement"] = {
            "client_name": engagement.client.name,
            "service_name": (engagement.service.name if engagement.service
                             else engagement.description),
            "expected_hours": engagement.expected_weekly_hours,
            "rate_label": _money(rate.hourly_cents),
            "weekend_label": (_money(rate.weekend_hourly_cents)
                              if rate.weekend_hourly_cents is not None else None),
        }
        context["first_week"] = first_week_preview(business, engagement, now)
    return context
