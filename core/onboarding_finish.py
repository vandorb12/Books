"""M13-005 slice C: final review, first backup offer and personalized finish
(step 7, DEC-ONBOARD-008 and DEC-ONBOARD-009).

Controlling documents: ONBOARDING_ROADMAP.md step 7 and §You're ready to get
started!, M13_TICKETS.md M13-005, DECISIONS.md DEC-ONBOARD-008/009,
PERMISSIONS.md §Authority by operation (backup is an operator **local
procedure**; the Owner column and every web grant carry a dash there) and
rule 5 (corrections are auditable, never a silent overwrite). The final
review is the current end of ``core.onboarding.STEPS``: it appears only when
every implemented step has a saved or skipped marker, summarizes the saved
records, offers the first backup as operator instructions (no browser
command, no server path, no off-site or restore claim) with a visible
**Skip for now**, and completes the book only through an explicit finish
POST under the same atomic progress-revision guard as every other guide
action.

Boundaries this slice keeps:
- no web completion of a backup: only the local ``server.py first-backup``
  command records a saved ``first_backup`` marker (core/onboarding_backup.py
  owns that row). The guide writes only its own Skip for now side of the one
  row, never rewrites a recorded marker, and the finish action touches no
  backup marker at all;
- the Overview reminder is a derived read of the durable marker: it survives
  restart and setup completion, stays until a saved marker carries a
  parseable timestamp, and a failed or unreadable attempt cannot clear it.
  It is separate from the migration reminder, which this slice leaves as is;
- the success screen appears once after the first successful finish
  redirects to the guide. Refresh displays the completed state. The
  fireworks are brief, silent, CSS-only and clear of controls; a
  reduced-motion browser gets a static state;
- the summary is derived from saved records (revalidated ids and saved
  labels), never from invented facts. Finishing records no hours, certifies
  no migration and certifies no recovery readiness;
- no financial write: the finish action writes only the BookSetup progress
  row. No posting, invoice, week, account, coverage or document record is
  created or changed here.
"""
import datetime
import math

from django.urls import reverse
from django.utils import timezone

from . import onboarding_account, onboarding_customer, onboarding_week
from .models import (WORK_WEEK_NEEDS_CONFIRMATION, BookSetup, BookSetupStep,
                     WorkWeek)

#: The stable marker key owned by the local command contract in
#: core/onboarding_backup.py. The guide writes only the Skip for now side of
#: this one row and never rewrites a recorded marker (rule 5).
BACKUP_KEY = "first_backup"

# Short summary labels for the three starting paths (DEC-ONBOARD-004).
STARTING_PATH_LABELS = {
    "new": "New business",
    "switch": "Switching from another system",
    "billing_now": "Billing before migration",
}

# Each skippable step and the existing page its skipped task returns to
# (DEC-ONBOARD-009: skipped tasks stay accessible without restarting setup).
SKIPPED_TASKS = {
    onboarding_customer.STEP_KEY: {
        "label": "First client and service",
        "action": "Add a client",
        "url_name": "client_create"},
    onboarding_week.STEP_KEY: {
        "label": "First work week and reminders",
        "action": "Review engagements",
        "url_name": "engagement_list"},
    onboarding_account.STEP_KEY: {
        "label": "Payment account",
        "action": "Add a payment account",
        "url_name": "account_list"},
}


def _timestamp(value):
    """Parse the marker's ISO-8601 timestamp; None when it cannot be read."""
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.datetime.fromisoformat(value)
        return stamp if timezone.is_aware(stamp) else None
    except ValueError:
        return None


def backup_state(setup):
    """Read the durable first-backup evidence for the final review and the
    Overview reminder. ``saved`` requires the recorded status *and* a
    parseable timestamp: a saved-but-unreadable marker is not evidence, so
    the reminder stays (M13_TICKETS.md 005: a failed attempt cannot clear
    it). Read-only: it records and clears nothing."""
    marker = BookSetupStep.objects.filter(setup=setup, key=BACKUP_KEY).first()
    if marker is None:
        return {"state": "absent"}
    if marker.status == BookSetupStep.STATUS_SKIPPED:
        return {"state": "skipped"}
    data = marker.data if isinstance(marker.data, dict) else {}
    stamp = _timestamp(data.get("completed_at"))
    if marker.status != BookSetupStep.STATUS_SAVED or stamp is None:
        return {"state": "unreadable"}
    return {"state": "saved", "completed_at": stamp}


def finish_problems(setup, steps):
    """Titles of the steps this finish POST cannot accept yet: every
    required step must be saved and every optional step saved or skipped
    (M13_TICKETS.md 005)."""
    markers = {marker.key: marker
               for marker in BookSetupStep.objects.filter(setup=setup)}
    problems = []
    for step in steps:
        marker = markers.get(step["key"])
        if marker is None:
            problems.append(step["title"])
        elif marker.status != BookSetupStep.STATUS_SAVED and not (
            step.get("skip") and marker.status == BookSetupStep.STATUS_SKIPPED
        ):
            problems.append(step["title"])
    return problems


def apply_finish(business, setup, steps):
    """Complete this book's guided setup. Runs inside the wizard's atomic
    transaction under the stored progress revision and writes only the
    BookSetup progress fields: no step marker, no backup evidence (only the
    local command records that), no posting, week, invoice, account or
    coverage change. The advanced revision makes every older wizard page
    stale, so a refreshed or retried finish cannot replay."""
    from .onboarding import SetupRefused

    problems = finish_problems(setup, steps)
    if problems:
        raise SetupRefused(
            400, "Finish becomes available once every step is saved or "
                 "skipped. Still open: " + ", ".join(problems) + ". "
                 "Your saved progress is kept.")
    setup.stage = BookSetup.STAGE_COMPLETED
    setup.current_step = ""
    setup.completed_at = timezone.now()
    setup.revision += 1
    setup.save(update_fields=["stage", "current_step", "completed_at",
                              "revision", "updated_at"])
    return {"level": "success", "message": "Setup complete.",
            "next": "book_setup", "finished": True}


def open_week(business, setup):
    """The first week the saved engagement already has open for confirmation
    under the existing eligibility contract, or None. Read-only: it creates
    no week and confirms nothing (DEC-ONBOARD-006 stays owner-confirmed)."""
    engagement, _, _ = onboarding_week.resolve_saved_engagement(setup)
    if engagement is None:
        return None
    week = WorkWeek.objects.filter(
        engagement=engagement,
        status=WORK_WEEK_NEEDS_CONFIRMATION).order_by("service_start_date").first()
    if week is None:
        return None
    return {"pk": week.pk, "start": week.service_start_date,
            "url": reverse("workweek_detail", kwargs={"pk": week.pk})}


def primary_action(business, setup, path):
    """The most useful next action derived from the saved path and records
    (ONBOARDING_ROADMAP.md §You're ready to get started!): guided migration
    leads with the existing review, a billing start links to the open week
    or to the missing setup step, and a book with nothing pending goes to
    Overview. It certifies nothing."""
    if path == "switch":
        return {"label": "Continue migrating my records",
                "url": reverse("historical_backfill_queue")}
    markers = {marker.key: marker
               for marker in BookSetupStep.objects.filter(setup=setup)}
    client = markers.get(onboarding_customer.STEP_KEY)
    if client is None or client.status == BookSetupStep.STATUS_SKIPPED:
        return {"label": "Add your first client",
                "url": reverse("client_create")}
    week = open_week(business, setup)
    if week is not None:
        return {"label": "Record my first week", "url": week["url"]}
    week_marker = markers.get(onboarding_week.STEP_KEY)
    if (week_marker is not None
            and week_marker.status == BookSetupStep.STATUS_SAVED) or path == "billing_now":
        return {"label": "Record my first week",
                "url": reverse("workweek_pending_list")}
    return {"label": "Go to Overview", "url": reverse("home")}


def review_context(business, setup):
    """Read-only context for the final review card and the success screen,
    derived from saved records: summary rows, skipped tasks with their
    existing-page links, the durable backup state and the primary action.
    Builds and writes nothing."""
    markers = {marker.key: marker
               for marker in BookSetupStep.objects.filter(setup=setup)}
    path = ""
    starting = markers.get("starting_path")
    if starting is not None and isinstance(starting.data, dict):
        path = starting.data.get("starting_path") or ""

    summary = [{"label": "Business", "detail": business.name}]
    if path in STARTING_PATH_LABELS:
        summary.append({"label": "Starting point",
                        "detail": STARTING_PATH_LABELS[path]})
    summary.append({"label": "Invoices",
                    "detail": "Default terms: "
                              + business.get_default_payment_term_display()})

    engagement, rate, problem = onboarding_week.resolve_saved_engagement(setup)
    if engagement:
        detail = (f"{engagement.client.name} · {engagement.service.name} · "
                  f"{onboarding_customer._money(rate.hourly_cents)} an hour "
                  f"from {rate.effective_from}")
        summary.append({"label": "First client", "detail": detail})
    elif problem == "stale":
        summary.append({"label": "First client", "detail": "Review the client, service and rate again."})

    week = markers.get(onboarding_week.STEP_KEY)
    if (week is not None and week.status == BookSetupStep.STATUS_SAVED
            and isinstance(week.data, dict)
            and week.data.get("first_expected_week_start")):
        summary.append({"label": "First expected week",
                        "detail": week.data["first_expected_week_start"]})

    current, problem = onboarding_account.resolve_saved_account(setup)
    if problem:
        summary.append({"label": "Payment account", "detail": "Review the account again."})
    if current:
        account = onboarding_account._reference(current)
        summary.append({"label": "Payment account",
                        "detail": " · ".join(filter(None, (
                            account["account_name"],
                            account.get("account_type_label"),
                            account.get("ownership_label"))))})

    skipped = []
    for key, task in SKIPPED_TASKS.items():
        marker = markers.get(key)
        if marker is not None and marker.status == BookSetupStep.STATUS_SKIPPED:
            skipped.append({"label": task["label"], "action": task["action"],
                            "url": reverse(task["url_name"])})

    return {"path": path, "summary": summary, "skipped": skipped,
            "backup": backup_state(setup),
            "open_week": open_week(business, setup),
            "primary": primary_action(business, setup, path),
            "migration": path in ("switch", "billing_now")}


def fireworks_sparks():
    """Layout data for the CSS-only celebration in book_setup_finish.html:
    three brief bursts of sparks. Pure data — no sound, image or script;
    the browser animates it once on load and the reduced-motion CSS shows a
    static state instead."""
    palette = ("#e05070", "#f0a03c", "#37b6a2", "#4c86d8", "#b57edc")
    sparks = []
    for burst, (cx, cy) in enumerate(((18, 46), (50, 22), (82, 46))):
        for spoke in range(8):
            angle = math.pi * 2 * spoke / 8
            sparks.append({
                "cx": cx, "cy": cy,
                "dx": round(math.cos(angle) * 42),
                "dy": round(math.sin(angle) * 30),
                "color": palette[spoke % len(palette)],
                "delay": round(0.12 * burst, 2),
            })
    return sparks
