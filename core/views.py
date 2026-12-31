"""M1 views: owner auth + configuration CRUD.

No invoicing, no ledger posting (MILESTONES.md M1 boundary).
"""

import io
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.core.cache import cache

from django.db import transaction
from django.views.decorators.http import require_GET
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect, render

from .forms import (
    BusinessForm,
    ClientForm,
    EffectiveRateForm,
    EngagementForm,
    ExpenseCaptureForm,
    ExpenseCategoryForm,
    FinancialAccountForm,
    InvoiceDraftTermsForm,
    PaymentSourceForm,
    PurchaseCreateForm,
    RateCorrectionForm,
    RetractionForm,
    RetractionRepairForm,
    ReceiptUploadForm,
    ServiceForm,
    WorkWeekAdjustmentForm,
    WorkWeekReopenForm,
)
from .models import (
    Business,
    Client,
    EffectiveRate,
    Engagement,
    ExpenseCategory,
    FinancialAccount,
    PaymentSource,
    Service,
    WorkWeek,
    WorkAdjustment,
    WorkWeekEvent,
    WORK_WEEK_NEEDS_CONFIRMATION,
    WORK_WEEK_CONFIRMED,
    WORK_WEEK_SKIPPED,
    INVOICE_STATUS_SUBMITTED,
)

# --- Login throttling ---------------------------------------------------------
# Small cache-backed limiter (technical plan: login throttling). 5 failures
# for the same (ip, username) within 10 minutes blocks that pair for 10 minutes.
THROTTLE_KEY = "login-fail:{ip}:{username}"
THROTTLE_LIMIT = 5
THROTTLE_WINDOW = 600  # seconds


def _render_login(request, form, *, browser_label="", remember_label=False):
    """Sign-in page. The optional browser name is display context only: it is
    never checked for access and is escaped by the template (M10-003 A)."""
    return render(request, "registration/login.html", {
        "form": form,
        "browser_label": browser_label,
        "remember_label": remember_label,
    })


def throttled_login(request):
    """Login with failed-attempt throttling. No public signup.

    M10-003 A: a successful sign-in mints an independent random audit
    reference for this login (never the session key, CSRF value or a
    fingerprint) and records the optional friendly browser name the owner
    chose. Neither grants access, and neither is stored on a page a customer
    can see or written to an export. Throttling and recovery are unchanged.
    """
    from . import week_identity

    if request.user.is_authenticated and request.method == "GET":
        return redirect("home")
    if request.method != "POST":
        remembered = week_identity.remembered_browser_label(request)
        return _render_login(request, AuthenticationForm(),
                             browser_label=remembered,
                             remember_label=bool(remembered))

    ip = request.META.get("REMOTE_ADDR", "unknown")
    form = AuthenticationForm(request, data=request.POST)
    username = (request.POST.get("username") or "").strip().lower()
    key = THROTTLE_KEY.format(ip=ip, username=username)
    # The name the owner typed (or left prefilled) is kept on redisplay and
    # cleaned the same way in every branch.
    label = week_identity.clean_browser_label(request.POST.get("browser_label"))
    remember = request.POST.get("remember_label") == "on"
    if cache.get(key + ":blocked"):
        form.add_error(None, "Too many failed attempts. Try again in 10 minutes.")
        return _render_login(request, form, browser_label=label, remember_label=remember)
    if form.is_valid():
        cache.delete(key)
        login(request, form.get_user())
        # After login(): auth login cycles the session key, and the audit
        # context must survive that cycle.
        week_identity.start_login_context(request, label=label)
        signed_in = redirect("home")
        week_identity.apply_browser_label_choice(
            request, signed_in, label=label, remember=remember)
        return signed_in
    failures = cache.get(key, 0) + 1
    cache.set(key, failures, THROTTLE_WINDOW)
    if failures >= THROTTLE_LIMIT:
        cache.set(key + ":blocked", True, THROTTLE_WINDOW)
    return _render_login(request, form, browser_label=label, remember_label=remember)


# --- Home -----------------------------------------------------------------------


@login_required
def home(request):
    from . import onboarding
    from . import onboarding_finish
    from .reminders import dashboard
    from django.utils import timezone
    from .models import BookSetup, OpmFetchChoice
    data = dashboard(timezone.now(), request.GET)
    # M13-001: guided setup invitation / resume checklist. Read-only here:
    # the card posts to the guide route. A completed setup shows nothing.
    business = Business.objects.first()
    setup = BookSetup.objects.filter(business=business).first() if business else None
    checklist = onboarding.checklist(setup) if (
        setup is not None and setup.stage != BookSetup.STAGE_COMPLETED) else []
    # M13-002: the saved starting path (DEC-ONBOARD-004). The migration
    # reminder is read from the durable marker and stays visible even after
    # the checklist closes; it posts nothing and changes no coverage state.
    starting_path = onboarding.saved_reference(setup, "starting_path").get(
        "starting_path", "") if setup is not None else ""
    # M13-005 slice C (DEC-ONBOARD-008): the first-backup reminder is a
    # derived read of the durable marker that only the local
    # server.py first-backup command records. It is separate from the
    # checklist and from the migration reminder, survives restart and setup
    # completion, and stays until a saved marker carries a valid timestamp;
    # no web action here can record or clear it.
    backup = onboarding_finish.backup_state(setup) if setup is not None else None
    return render(request, "core/home.html", {
        **data,
        "holiday_setup_pending": not OpmFetchChoice.objects.filter(choice__in=["accepted", "declined"]).exists(),
        "business": business,
        "book_setup": setup,
        "book_setup_checklist": checklist,
        "setup_starting_path": starting_path,
        "setup_backup_reminder": setup is not None and backup["state"] != "saved" and (
            setup.stage == BookSetup.STAGE_COMPLETED
            or backup["state"] == "skipped"),
        "book_setup_all_saved": setup is not None and checklist and all(
            row["state"] == "saved" for row in checklist),
        "clients": Client.objects.order_by("name"),
        "engagements": Engagement.objects.select_related("client").order_by("client__name"),
        "services": Service.objects.order_by("name"),
        "categories": ExpenseCategory.objects.order_by("name"),
        "payment_sources": PaymentSource.objects.order_by("name"),
        "accounts": FinancialAccount.objects.order_by("name"),
    })


# --- Business settings -------------------------------------------------------------


def _certificate_storage():
    """DEC-NET-011. Describe the server OS without probing the backup host."""
    import platform
    from django.conf import settings

    if getattr(settings, "BOOKS_SERVE_MODE", "") != "builtin":
        return None
    return {
        "Linux": "Default Linux signing key directory: /var/lib/books-ca",
        "Windows": "Ask the administrator for the protected certificate folder on this Windows host.",
    }.get(platform.system(), "Ask the administrator where the server stores its certificate keys.")


@login_required
def business_settings(request):
    business = Business.objects.first()
    from .workweeks import latest_due_week, next_confirmation
    from django.utils import timezone
    now = timezone.now()
    through = latest_due_week(business, now) if business else None
    form = BusinessForm(request.POST or None, instance=business)
    if through:
        form.fields["confirmation_time"].help_text = (
            "Pacific time. The first selected weekday on or after service Friday. "
            f"Next scheduled under saved settings: {next_confirmation(business, now):%a %b %d, %Y at %I:%M %p %Z}. "
            "Weeks already due stay available.")
    if request.method == "POST" and form.is_valid():
        if through and {"confirmation_time", "confirmation_weekday"}.intersection(form.changed_data):
            business.confirmation_due_through = through
        form.save()
        messages.success(request, "Business settings saved.")
        return redirect("home")
    return render(request, "core/form_page.html", {
        "title": "Business settings",
        "certificate_storage": _certificate_storage(),
        "form": form,
        "submit_label": "Save settings",
        "cancel_url": "home",
    })


# --- Clients -----------------------------------------------------------------------


@login_required
def client_list(request):
    return render(request, "core/clients_list.html", {
        "clients": Client.objects.order_by("name"),
    })


@login_required
def client_create(request):
    form = ClientForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        client = form.save()
        messages.success(request, f"Client “{client.name}” created.")
        return redirect("client_detail", pk=client.pk)
    return render(request, "core/form_page.html", {
        "title": "New client", "form": form, "submit_label": "Create client", "cancel_url": "client_list",
    })


@login_required
def client_detail(request, pk):
    client = get_object_or_404(Client, pk=pk)
    form = ClientForm(request.POST or None, instance=client)
    if request.method == "POST" and "toggle" not in request.POST and form.is_valid():
        form.save()
        messages.success(request, f"Client “{client.name}” updated.")
        return redirect("client_detail", pk=client.pk)
    return render(request, "core/clients_list.html", {
        "clients": [client],
        "detail": client,
        "form": form,
        "engagements": client.engagements.select_related("client").prefetch_related("rates").order_by("-created_at"),
    })


@login_required
@transaction.atomic
def client_toggle(request, pk):
    if request.method != "POST":
        return redirect("client_list")
    client = get_object_or_404(Client, pk=pk)
    client.is_active = not client.is_active
    client.save(update_fields=["is_active", "updated_at"])
    state = "deactivated" if not client.is_active else "reactivated"
    messages.success(request, f"Client “{client.name}” {state}. Records that reference it are preserved.")
    return redirect("client_detail", pk=client.pk)


# --- Engagements and rates -------------------------------------------------------------


@login_required
def service_list(request):
    return render(request, "core/services_list.html", {
        "services": Service.objects.order_by("name"),
    })


@login_required
def service_create(request):
    form = ServiceForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        service = form.save()
        messages.success(request, f"Service “{service.name}” added to the menu.")
        return redirect("service_list")
    return render(request, "core/form_page.html", {
        "title": "Add service to menu", "form": form,
        "submit_label": "Add service", "cancel_url": "service_list",
    })


@login_required
def service_update(request, pk):
    service = get_object_or_404(Service, pk=pk)
    form = ServiceForm(request.POST or None, instance=service)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Service menu name updated. Existing engagement descriptions are unchanged.")
        return redirect("service_list")
    return render(request, "core/form_page.html", {
        "title": f"Edit service: {service.name}", "form": form,
        "submit_label": "Save service", "cancel_url": "service_list",
    })


@login_required
@transaction.atomic
def service_toggle(request, pk):
    if request.method != "POST":
        return redirect("service_list")
    service = get_object_or_404(Service, pk=pk)
    service.is_active = not service.is_active
    service.save(update_fields=["is_active", "updated_at"])
    messages.success(request, f"Service “{service.name}” {'reactivated' if service.is_active else 'deactivated'}.")
    return redirect("service_list")


@login_required
def engagement_list(request):
    return render(request, "core/engagements_list.html", {
        "engagements": Engagement.objects.select_related("client").order_by("client__name", "description"),
    })


@login_required
def engagement_create(request):
    form = EngagementForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        engagement = form.save()
        messages.success(request, f"Engagement “{engagement.description}” created.")
        return redirect("engagement_detail", pk=engagement.pk)
    return render(request, "core/form_page.html", {
        "title": "New engagement", "form": form, "submit_label": "Create engagement", "cancel_url": "engagement_list",
    })


@login_required
def engagement_detail(request, pk):
    engagement = get_object_or_404(Engagement.objects.select_related("client"), pk=pk)
    form = EngagementForm(request.POST or None, instance=engagement)
    rate_form = EffectiveRateForm()
    if request.method == "POST":
        if "add_rate" in request.POST:
            rate_form = EffectiveRateForm(request.POST)
            if rate_form.is_valid():
                if EffectiveRate.objects.filter(
                    engagement=engagement, effective_from=rate_form.cleaned_data["effective_from"],
                    is_current=True,
                ).exists():
                    rate_form.add_error(
                        "effective_from", "A rate with this effective date already exists for this engagement."
                    )
            if rate_form.is_valid():
                rate = rate_form.save(commit=False)
                rate.engagement = engagement
                rate.save()
                messages.success(request, f"Rate {rate} added.")
                return redirect("engagement_detail", pk=engagement.pk)
        elif "toggle" not in request.POST and form.is_valid():
            form.save()
            messages.success(request, "Engagement updated. Existing rates are unchanged.")
            return redirect("engagement_detail", pk=engagement.pk)
    return render(request, "core/engagement_detail.html", {
        "engagement": engagement,
        "form": form,
        "rate_form": rate_form,
        "rates": engagement.rates.select_related("supersedes").all(),
    })


@login_required
def rate_correct(request, pk):
    original = get_object_or_404(EffectiveRate.objects.select_related("engagement", "engagement__client"), pk=pk)
    if not original.is_current:
        messages.error(request, "This rate was already superseded. Correct its current replacement instead.")
        return redirect("engagement_detail", pk=original.engagement_id)
    initial = {
        "effective_from": original.effective_from,
        "hourly_rate": Decimal(original.hourly_cents) / Decimal(100),
        "weekend_rate": (Decimal(original.weekend_hourly_cents) / 100
                         if original.weekend_hourly_cents is not None else None),
    }
    form = RateCorrectionForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        effective_from = form.cleaned_data["effective_from"]
        hourly_cents = int(form.cleaned_data["hourly_rate"] * 100)
        weekend = form.cleaned_data["weekend_rate"]
        weekend_cents = int(weekend * 100) if weekend is not None else None
        if "weekend_rate" not in request.POST:
            weekend_cents = original.weekend_hourly_cents
        if (effective_from == original.effective_from and hourly_cents == original.hourly_cents
                and weekend_cents == original.weekend_hourly_cents):
            form.add_error(None, "Change the date or hourly rate to make a correction.")
        elif EffectiveRate.objects.filter(
            engagement_id=original.engagement_id, effective_from=effective_from, is_current=True
        ).exclude(pk=original.pk).exists():
            form.add_error("effective_from", "Another current rate already uses this date.")
        else:
            with transaction.atomic():
                current = EffectiveRate.objects.get(pk=original.pk)
                if not current.is_current:
                    form.add_error(None, "This rate was already corrected. Reload the engagement.")
                else:
                    current.is_current = False
                    current.save(update_fields=["is_current"])
                    EffectiveRate.objects.create(
                        engagement_id=current.engagement_id,
                        effective_from=effective_from,
                        hourly_cents=hourly_cents,
                        weekend_hourly_cents=weekend_cents,
                        supersedes=current,
                        correction_reason=form.cleaned_data["reason"],
                    )
                    messages.success(request, "Rate corrected. The original remains in the history below.")
                    return redirect("engagement_detail", pk=current.engagement_id)
    return render(request, "core/rate_correct.html", {
        "original": original, "form": form,
    })


@login_required
@transaction.atomic
def engagement_toggle(request, pk):
    if request.method != "POST":
        return redirect("engagement_list")
    engagement = get_object_or_404(Engagement, pk=pk)
    engagement.is_active = not engagement.is_active
    engagement.save(update_fields=["is_active", "updated_at"])
    state = "deactivated" if not engagement.is_active else "reactivated"
    messages.success(request, f"Engagement “{engagement.description}” {state}. Rates are preserved.")
    return redirect("engagement_detail", pk=engagement.pk)


# --- Expense categories ------------------------------------------------------------------


@login_required
def category_list(request):
    return render(request, "core/categories_list.html", {
        "categories": ExpenseCategory.objects.order_by("name"),
    })


@login_required
def category_create(request):
    form = ExpenseCategoryForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        category = form.save()
        messages.success(request, f"Category “{category.name}” added.")
        return redirect("category_list")
    return render(request, "core/form_page.html", {
        "title": "New expense category", "form": form, "submit_label": "Add category", "cancel_url": "category_list",
    })


@login_required
def category_update(request, pk):
    category = get_object_or_404(ExpenseCategory, pk=pk)
    form = ExpenseCategoryForm(request.POST or None, instance=category)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Category “{category.name}” updated.")
        return redirect("category_list")
    return render(request, "core/form_page.html", {
        "title": f"Edit category “{category.name}”", "form": form, "submit_label": "Save category", "cancel_url": "category_list",
    })


@login_required
@transaction.atomic
def category_toggle(request, pk):
    if request.method != "POST":
        return redirect("category_list")
    category = get_object_or_404(ExpenseCategory, pk=pk)
    category.is_active = not category.is_active
    category.save(update_fields=["is_active", "updated_at"])
    state = "deactivated" if not category.is_active else "reactivated"
    messages.success(request, f"Category “{category.name}” {state}. History is preserved.")
    return redirect("category_list")


# --- Payment sources ---------------------------------------------------------------------


@login_required
def payment_source_list(request):
    return render(request, "core/payment_sources_list.html", {
        "payment_sources": PaymentSource.objects.order_by("name"),
    })


@login_required
def payment_source_create(request):
    form = PaymentSourceForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        source = form.save()
        messages.success(request, f"Payment source “{source.name}” added.")
        return redirect("payment_source_list")
    return render(request, "core/form_page.html", {
        "title": "New payment source", "form": form, "submit_label": "Add payment source", "cancel_url": "payment_source_list",
    })


@login_required
def payment_source_update(request, pk):
    source = get_object_or_404(PaymentSource, pk=pk)
    form = PaymentSourceForm(request.POST or None, instance=source)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Payment source “{source.name}” updated.")
        return redirect("payment_source_list")
    return render(request, "core/form_page.html", {
        "title": f"Edit payment source “{source.name}”", "form": form, "submit_label": "Save payment source", "cancel_url": "payment_source_list",
    })


@login_required
@transaction.atomic
def payment_source_toggle(request, pk):
    if request.method != "POST":
        return redirect("payment_source_list")
    source = get_object_or_404(PaymentSource, pk=pk)
    source.is_active = not source.is_active
    source.save(update_fields=["is_active", "updated_at"])
    state = "deactivated" if not source.is_active else "reactivated"
    messages.success(request, f"Payment source “{source.name}” {state}.")
    return redirect("payment_source_list")


# --- Financial accounts --------------------------------------------------------------------


@login_required
def account_list(request):
    return render(request, "core/accounts_list.html", {
        "accounts": FinancialAccount.objects.order_by("name"),
    })


@login_required
def account_create(request):
    form = FinancialAccountForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        account = form.save()
        messages.success(request, f"Account “{account.name}” added.")
        return redirect("account_list")
    return render(request, "core/form_page.html", {
        "title": "New financial account", "form": form, "submit_label": "Add account", "cancel_url": "account_list",
    })


@login_required
def account_update(request, pk):
    account = get_object_or_404(FinancialAccount, pk=pk)
    form = FinancialAccountForm(request.POST or None, instance=account)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Account “{account.name}” updated.")
        return redirect("account_list")
    return render(request, "core/form_page.html", {
        "title": f"Edit account “{account.name}”", "form": form, "submit_label": "Save account", "cancel_url": "account_list",
    })


@login_required
@transaction.atomic
def account_toggle(request, pk):
    if request.method != "POST":
        return redirect("account_list")
    account = get_object_or_404(FinancialAccount, pk=pk)
    account.is_active = not account.is_active
    account.save(update_fields=["is_active", "updated_at"])
    state = "deactivated" if not account.is_active else "reactivated"
    messages.success(request, f"Account “{account.name}” {state}. Definition is preserved.")
    return redirect("account_list")


# --- M2-001: Work weeks -------------------------------------------------------


@login_required
def workweek_pending_list(request):
    """Show all needs_confirmation work weeks, grouped by engagement.

    Also materializes eligible weeks for active engagements (idempotent).
    Hours-only display (M0: "The UI asks for hours only, not dollars").
    """
    from .workweeks import (
        materialize_eligible_weeks,
        get_holiday_suggestions,
        missing_holiday_years,
    )

    for eng in Engagement.objects.filter(
        is_active=True, first_expected_week_start__isnull=False
    ):
        materialize_eligible_weeks(eng)

    pending = (
        WorkWeek.objects.filter(status=WORK_WEEK_NEEDS_CONFIRMATION).exclude(legacy_coverage__is_reviewed=True)
        .select_related("engagement", "engagement__client")
        .prefetch_related("adjustments")
        .order_by("-service_start_date")
    )
    groups: dict[int, list] = {}
    for ww in pending:
        groups.setdefault(ww.engagement_id, []).append(ww)

    for ww in pending:
        ww.holidays = get_holiday_suggestions(ww)
        ww.missing_years = missing_holiday_years(ww)

    return render(request, "core/workweek_pending.html", {
        "groups": groups,
        "setup_needed": Engagement.objects.filter(
            is_active=True, first_expected_week_start__isnull=True
        ),
    })


@login_required
def workweek_unbilled_list(request):
    """Show confirmed work weeks with positive hours (unbilled queue)."""
    from .receivables import unallocated_weeks
    unbilled = unallocated_weeks().select_related("engagement__client").order_by("-service_start_date")
    unbilled_positive = [ww for ww in unbilled if ww.effective_hours > 0]
    zero_hours = [ww for ww in unbilled if ww.effective_hours == 0]
    return render(request, "core/workweek_unbilled.html", {
        "unbilled": unbilled_positive,
        "zero_hours": zero_hours,
    })


@login_required
def workweek_detail(request, pk):
    """Detail view for a single work week with adjustments and events."""
    ww = get_object_or_404(
        WorkWeek.objects.select_related("engagement", "engagement__client"),
        pk=pk,
    )
    return _render_workweek_detail(request, ww)


def _render_workweek_detail(request, ww, adj_form=None, reopen_form=None,
                            correction_form=None, skip_reason=None):
    """Render week details, including entered adjustment values and errors.

    M10-002: every ordinary write form is issued fresh write credentials
    (a new submission id, the week's current revision and the saved-hours
    display context) when it is rendered. Re-rendering after a validation
    error keeps the entered values and never touches the revision.
    """
    from .workweeks import get_holiday_suggestions, missing_holiday_years
    from .week_forms import week_command, parse_week_command
    from .week_identity import attach_week_attribution
    from .forms import WorkWeekCorrectionForm
    from .work_calendar import calendar_return_url

    if request.method == "POST":
        # An invalid form can also be stale. Never attach the previously
        # entered values to a newer revision when displaying field errors.
        original = parse_week_command(request, ww)
        if original["expected_revision"] != ww.revision:
            fields = (("Service date", "service_date"), ("Category", "category"),
                      ("Hours", "hours"), ("Note", "note"), ("Reason", "reason"))
            return _render_week_conflict(
                request, ww, action_label="change this week",
                proposal=[(label, request.POST.get(key, "")) for label, key in fields],
                saved_hours_seen=original["saved_hours_seen"])
    ww.holidays = get_holiday_suggestions(ww)
    ww.missing_years = missing_holiday_years(ww)
    adjustments = list(ww.adjustments.select_related('reviewed_rate'))
    events = list(ww.events.all())
    # M10-003 A: one receipt query maps every saved adjustment and every
    # history event to its login context. No query runs per row.
    attach_week_attribution(ww, adjustments, events)
    if adj_form is None:
        adj_form = WorkWeekAdjustmentForm(week=ww)
    if reopen_form is None:
        reopen_form = WorkWeekReopenForm()
    if correction_form is None:
        correction_form = WorkWeekCorrectionForm()
    total = ww.effective_hours
    commands = {name: week_command(request, ww, name, total)
                for name in ("confirm", "reopen", "skip", "correct")}
    from .daily_entry import daily_entry_eligible
    return render(request, "core/workweek_detail.html", {
        "ww": ww,
        "adjustments": adjustments,
        "events": events,
        "adj_form": adj_form,
        "reopen_form": reopen_form,
        "correction_form": correction_form,
        "skip_reason": skip_reason,
        "commands": commands,
        "effective_hours": total,
        # M10-006: day entry only where every service day is actually known.
        # A weekly-only total, a nonstandard baseline or a protected week keeps
        # the weekly controls above.
        "daily_entry_available": daily_entry_eligible(ww),
        "invoice_allocation": ww.allocations.select_related("invoice").order_by("-is_active", "-created_at").first(),
        "legacy_covered": ww.legacy_coverage.filter(is_reviewed=True).exists(),
        # M10-005: when the calendar opened this week it passed its own view,
        # date and filters as cal_* query params; the back link returns there
        # through the fixed calendar path with re-validated params. No
        # caller-supplied URL is ever followed. Without them the template
        # shows the plain Work-nav calendar link.
        "calendar_return_url": calendar_return_url(request),
    })


def _week_metadata_or_fail(request, ww):
    """Parse a POST form's hidden write credentials. Returns (metadata, None)
    or (None, redirect): missing or malformed metadata fails safely with no
    write, and the expected revision is never inferred (M10-002)."""
    from .week_forms import parse_week_command, WeekCommandMetadataError

    try:
        return parse_week_command(request, ww), None
    except WeekCommandMetadataError as e:
        messages.error(request, str(e))
        return None, redirect("workweek_detail", pk=ww.pk)


def _week_error_text(exc):
    """Readable text of a domain/validation error (no repr brackets)."""
    return " ".join(str(m) for m in exc.messages)


def _week_login_context(request):
    """M10-003 A: the audit context every 002 week command records.

    The login reference is the independent random UUID minted at this sign-in
    and the browser label is the owner's optional friendly name. Both are
    optional: a session created before login context existed contributes empty
    strings, and the receipt records that honestly instead of guessing.
    Neither value is read back for authorization."""
    from .week_identity import week_login_context

    return week_login_context(request)


def _week_changed_retry(request):
    """A changed reuse of an accepted submission id: the owner reviews the
    saved week and re-applies as a fresh submission (PERMISSIONS.md)."""
    messages.error(
        request,
        "This submission was already used for a different change. Review "
        "the saved week, then make a fresh edit.")


def _adjustment_proposal(form):
    """The rejected adjustment (or plain confirm) exactly as entered."""
    if form is None:
        return [("Proposal", "Confirm the hours exactly as this page showed them")]
    data = form.cleaned_data
    return [
        ("Service date", data["service_date"] or dict(form.fields["undated_rate"].choices)[data["undated_rate"]]),
        ("Category", data["category"]),
        ("Hours", f"{data['hours']:+.2f}"),
        ("Note", data.get("note", "")),
    ]


def _render_week_conflict(request, ww, *, action_label, proposal,
                          saved_hours_seen=None):
    """M10-002 conflict page: the current saved facts next to the rejected
    proposal, with explicit review-and-fresh-edit or discard. Nothing is
    merged, no stale write credentials are refreshed, no values travel in a
    URL, and every rejected input is escaped by the template.

    M10-003 A: the saved adjustments also show which login recorded each one,
    so a competing change from another tab or browser is recognizable."""
    from .week_identity import attach_week_attribution

    ww = WorkWeek.objects.get(pk=ww.pk)
    adjustments = list(ww.adjustments.select_related('reviewed_rate'))
    attach_week_attribution(ww, adjustments, [])
    rows = [(label, str(value).strip()) for label, value in proposal
            if str(value).strip()]
    return render(request, "core/week_conflict.html", {
        "ww": ww,
        "adjustments": adjustments,
        "action_label": action_label,
        "rows": rows,
        "saved_hours_seen": saved_hours_seen,
    }, status=409)


@login_required
def workweek_confirm(request, pk):
    """Confirm a needs_confirmation work week (M10-002: revision-guarded).

    The confirm and any entered adjustment commit together through
    execute_week_change, or neither does. A stale revision shows the
    conflict page instead of overwriting a competing change.
    """
    ww = get_object_or_404(WorkWeek, pk=pk)
    if request.method != "POST":
        return redirect("workweek_detail", pk=pk)
    from django.core.exceptions import ValidationError
    from .week_changes import (
        OP_CONFIRM, WeekChangeConflict, WeekSubmissionReuse, execute_week_change,
    )

    meta, fail = _week_metadata_or_fail(request, ww)
    if fail is not None:
        return fail

    form = None
    if any(request.POST.get(field, "").strip() for field in ("service_date", "undated_rate", "category", "hours", "note")):
        form = WorkWeekAdjustmentForm(request.POST, week=ww)
        if not form.is_valid():
            return _render_workweek_detail(request, ww, adj_form=form)

    try:
        result = execute_week_change(
            week_id=ww.pk,
            expected_revision=meta["expected_revision"],
            user=request.user,
            submission_id=meta["submission_id"],
            operation=OP_CONFIRM,
            payload=None if form is None else {"adjustment": form.cleaned_data},
            source="browser",
            **_week_login_context(request),
        )
    except WeekChangeConflict:
        return _render_week_conflict(
            request, ww, action_label="confirm this week",
            proposal=_adjustment_proposal(form),
            saved_hours_seen=meta["saved_hours_seen"])
    except WeekSubmissionReuse:
        _week_changed_retry(request)
        return redirect("workweek_detail", pk=pk)
    except ValidationError as e:
        # Domain restrictions (invoice hold, reviewed coverage, negative
        # total) and malformed payloads: nothing was written.
        if form is not None:
            form.add_error(None, e)
            ww.refresh_from_db()
            return _render_workweek_detail(request, ww, adj_form=form)
        messages.error(request, _week_error_text(e))
        return redirect("workweek_detail", pk=pk)
    if result.replayed:
        messages.info(request, "This confirmation was already recorded. The week keeps its saved outcome; nothing was changed again.")
    else:
        messages.success(request, f"Week {ww.service_start_date}–{ww.service_end_date} confirmed.")
    return redirect("workweek_detail", pk=pk)


@login_required
def workweek_skip(request, pk):
    """Skip a needs_confirmation work week (M10-002: revision-guarded)."""
    ww = get_object_or_404(WorkWeek, pk=pk)
    if request.method != "POST":
        return redirect("workweek_detail", pk=pk)
    from django.core.exceptions import ValidationError
    from .week_changes import (
        OP_SKIP, WeekChangeConflict, WeekSubmissionReuse, execute_week_change,
    )

    meta, fail = _week_metadata_or_fail(request, ww)
    if fail is not None:
        return fail
    reason = request.POST.get("reason", "").strip()
    try:
        result = execute_week_change(
            week_id=ww.pk,
            expected_revision=meta["expected_revision"],
            user=request.user,
            submission_id=meta["submission_id"],
            operation=OP_SKIP,
            payload={"reason": reason},
            source="browser",
            **_week_login_context(request),
        )
    except WeekChangeConflict:
        return _render_week_conflict(
            request, ww, action_label="skip this week",
            proposal=[("Reason", reason)],
            saved_hours_seen=meta["saved_hours_seen"])
    except WeekSubmissionReuse:
        _week_changed_retry(request)
        return redirect("workweek_detail", pk=pk)
    except ValidationError as e:
        messages.error(request, _week_error_text(e))
        if e.messages and len(reason) > 2000:
            return _render_workweek_detail(request, ww, skip_reason=reason)
        return redirect("workweek_detail", pk=pk)
    if result.replayed:
        messages.info(request, "This skip was already recorded. Nothing was changed again.")
    else:
        messages.success(request, f"Week {ww.service_start_date}–{ww.service_end_date} skipped.")
    return redirect("workweek_detail", pk=pk)


@login_required
def workweek_reopen(request, pk):
    """Reopen a skipped work week with a required reason and the
    acknowledgment (M10-002: revision-guarded)."""
    ww = get_object_or_404(WorkWeek, pk=pk)
    if request.method != "POST":
        return redirect("workweek_detail", pk=pk)
    from django.core.exceptions import ValidationError
    from .week_changes import (
        OP_REOPEN, WeekChangeConflict, WeekSubmissionReuse, execute_week_change,
    )

    meta, fail = _week_metadata_or_fail(request, ww)
    if fail is not None:
        return fail
    form = WorkWeekReopenForm(request.POST)
    if not form.is_valid():
        return _render_workweek_detail(request, ww, reopen_form=form)
    reason = form.cleaned_data["reason"]
    try:
        result = execute_week_change(
            week_id=ww.pk,
            expected_revision=meta["expected_revision"],
            user=request.user,
            submission_id=meta["submission_id"],
            operation=OP_REOPEN,
            payload={"reason": reason},
            source="browser",
            **_week_login_context(request),
        )
    except WeekChangeConflict:
        return _render_week_conflict(
            request, ww, action_label="reopen this week",
            proposal=[("Reason", reason)],
            saved_hours_seen=meta["saved_hours_seen"])
    except WeekSubmissionReuse:
        _week_changed_retry(request)
        return redirect("workweek_detail", pk=pk)
    except ValidationError as e:
        form.add_error(None, e)
        return _render_workweek_detail(request, ww, reopen_form=form)
    if result.replayed:
        messages.info(request, "This reopen was already recorded. Nothing was changed again.")
    else:
        messages.success(request, "Week reopened. It is back in Needs Confirmation.")
    return redirect("workweek_detail", pk=pk)


@login_required
def workweek_add_adjustment(request, pk):
    """Add a signed adjustment to a needs_confirmation work week
    (M10-002: revision-guarded)."""
    ww = get_object_or_404(WorkWeek, pk=pk)
    if request.method != "POST":
        return redirect("workweek_detail", pk=pk)
    from django.core.exceptions import ValidationError
    from .week_changes import (
        OP_ADD_ADJUSTMENT, WeekChangeConflict, WeekSubmissionReuse, execute_week_change,
    )

    meta, fail = _week_metadata_or_fail(request, ww)
    if fail is not None:
        return fail
    form = WorkWeekAdjustmentForm(request.POST, week=ww)
    if not form.is_valid():
        return _render_workweek_detail(request, ww, adj_form=form)
    try:
        result = execute_week_change(
            week_id=ww.pk,
            expected_revision=meta["expected_revision"],
            user=request.user,
            submission_id=meta["submission_id"],
            operation=OP_ADD_ADJUSTMENT,
            payload=form.cleaned_data,
            source="browser",
            **_week_login_context(request),
        )
    except WeekChangeConflict:
        return _render_week_conflict(
            request, ww, action_label="save this adjustment",
            proposal=_adjustment_proposal(form),
            saved_hours_seen=meta["saved_hours_seen"])
    except WeekSubmissionReuse:
        _week_changed_retry(request)
        return redirect("workweek_detail", pk=pk)
    except ValidationError as e:
        form.add_error(None, e)
        ww.refresh_from_db()
        return _render_workweek_detail(request, ww, adj_form=form)
    if result.replayed:
        messages.info(request, "This adjustment was already saved. Nothing was added a second time.")
    else:
        messages.success(request, "Adjustment added.")
    return redirect("workweek_detail", pk=pk)


@login_required
def workweek_correct(request, pk):
    """Start an auditable correction on a confirmed work week (D-6).

    Requires a reason and fresh write credentials (M10-002). Returns the
    week to Needs Confirmation so the owner can append signed correction
    adjustments and then reconfirm. The original confirmation event is
    preserved in the immutable audit trail.
    """
    ww = get_object_or_404(WorkWeek, pk=pk)
    from django.core.exceptions import ValidationError
    from .week_changes import (
        OP_START_CORRECTION, WeekChangeConflict, WeekSubmissionReuse, execute_week_change,
    )
    from .forms import WorkWeekCorrectionForm

    if request.method == "POST":
        meta, fail = _week_metadata_or_fail(request, ww)
        if fail is not None:
            return fail
        form = WorkWeekCorrectionForm(request.POST)
        if not form.is_valid():
            messages.error(request, "Enter a reason before reopening this week.")
            return _render_workweek_detail(request, ww, correction_form=form)
        reason = form.cleaned_data["reason"]
        try:
            result = execute_week_change(
                week_id=ww.pk,
                expected_revision=meta["expected_revision"],
                user=request.user,
                submission_id=meta["submission_id"],
                operation=OP_START_CORRECTION,
                payload={"reason": reason},
                source="browser",
                **_week_login_context(request),
            )
        except WeekChangeConflict:
            return _render_week_conflict(
                request, ww, action_label="change the confirmed hours",
                proposal=[("Reason", reason)],
                saved_hours_seen=meta["saved_hours_seen"])
        except WeekSubmissionReuse:
            _week_changed_retry(request)
            return redirect("workweek_detail", pk=pk)
        except ValidationError as e:
            # Invoice holds, reviewed coverage and over-long reasons reach
            # the owner here; the week and its revision are unchanged.
            messages.error(request, _week_error_text(e))
            form.add_error("reason", e)
            return _render_workweek_detail(request, ww, correction_form=form)
        if result.replayed:
            messages.info(request, "This correction was already started. Nothing was changed again.")
        else:
            messages.success(
                request,
                f"Correction started. Week {ww.service_start_date}–{ww.service_end_date} "
                "is open for editing. Change the hours below, then confirm this week again."
            )
    return redirect("workweek_detail", pk=pk)


@login_required
def workweek_daily_entry(request, pk):
    """Enter the selected week's hours day by day (M10-006, DEC-WORK-MANUAL-009).

    Manual entry describes this week alone: the engagement's expected hours, the
    week's stored baseline and every other week stay as they are. The write runs
    through the existing audited command boundary — one revision claim, one
    receipt, an exact replay of an identical submission, a distinct conflict for
    a stale one, and nothing written when any day is refused. Cancel is a link,
    so it cannot write. Weeks whose hours are only known as a weekly total, and
    confirmed, skipped, invoice-held or reviewed-legacy weeks, are sent back to
    the weekly flow that already protects them.
    """
    ww = get_object_or_404(
        WorkWeek.objects.select_related("engagement", "engagement__client"), pk=pk,
    )
    from django.core.exceptions import ValidationError
    from .daily_entry import entry_block_reason, known_day_hours
    from .forms import DailyEntryForm
    from .week_changes import (
        OP_DAILY_ENTRY, WeekChangeConflict, WeekSubmissionReuse, execute_week_change,
    )
    from .workweeks import get_holiday_suggestions

    blocked = entry_block_reason(ww)
    if blocked is not None:
        messages.info(request, blocked)
        return redirect("workweek_detail", pk=pk)
    known = known_day_hours(ww)
    holidays = dict(get_holiday_suggestions(ww))

    if request.method != "POST":
        return _render_daily_entry(
            request, ww, DailyEntryForm(week=ww, known_days=known, holidays=holidays))

    meta, fail = _week_metadata_or_fail(request, ww)
    if fail is not None:
        return fail
    intent = request.POST.get("intent", "")
    form = DailyEntryForm(request.POST, week=ww, known_days=known, holidays=holidays)
    if not form.is_valid() or intent not in ("save", "confirm"):
        # An invalid form can also be stale: another tab already changed this
        # week, so a value that was unchanged when the page was opened is now a
        # change without a reason. Show the conflict with the entered values for
        # comparison instead of re-rendering the stale values with fresh
        # credentials on the newer revision, which would rebase them (M10_006
        # review; M10_ROADMAP: preserve proposed edits for comparison on conflict).
        if meta["expected_revision"] != ww.revision:
            return _render_week_conflict(
                request, ww, action_label="save these day hours",
                proposal=[(row["label"], f"{row['hours'].value()}") for row in form.rows()],
                saved_hours_seen=meta["saved_hours_seen"])
        if intent not in ("save", "confirm"):
            form.add_error(None, "Choose Save day changes or Save and confirm this week.")
        return _render_daily_entry(request, ww, form)
    try:
        result = execute_week_change(
            week_id=ww.pk,
            expected_revision=meta["expected_revision"],
            user=request.user,
            submission_id=meta["submission_id"],
            operation=OP_DAILY_ENTRY,
            payload={"days": form.entries, "confirm": intent == "confirm"},
            source="browser",
            **_week_login_context(request),
        )
    except WeekChangeConflict:
        return _render_week_conflict(
            request, ww, action_label="save these day hours",
            proposal=[(row["label"], f"{row['hours'].value()}") for row in form.rows()],
            saved_hours_seen=meta["saved_hours_seen"])
    except WeekSubmissionReuse:
        _week_changed_retry(request)
        return redirect("workweek_detail", pk=pk)
    except ValidationError as e:
        # A refused plan (a day outside the week, a changed day without a reason,
        # a week that closed under this form) rolls back completely: re-render the
        # entry with the current saved days and the entered values.
        ww.refresh_from_db()
        if meta["expected_revision"] != ww.revision:
            return _render_week_conflict(
                request, ww, action_label="save these day hours",
                proposal=[(row["label"], str(row["hours"].value())) for row in form.rows()],
                saved_hours_seen=meta["saved_hours_seen"])
        known = known_day_hours(ww)
        if known is None:
            messages.error(request, _week_error_text(e))
            return redirect("workweek_detail", pk=pk)
        form.add_error(None, e)
        return _render_daily_entry(request, ww, form)
    new_total = result.week.effective_hours
    if result.replayed:
        messages.info(request, "These day hours were already saved. The week keeps "
                               "its saved outcome; nothing was changed again.")
    elif intent == "confirm":
        messages.success(
            request,
            f"Week {ww.service_start_date}–{ww.service_end_date} confirmed at "
            f"{new_total} hours. This change applies to this week only.")
    else:
        messages.success(
            request,
            f"Day hours saved for this week: {new_total} hours. The engagement's "
            "usual hours and every other week are unchanged.")
    if intent == "confirm":
        return redirect("workweek_detail", pk=pk)
    return redirect("workweek_daily_entry", pk=pk)


def _render_daily_entry(request, ww, form):
    """Render the day-entry page with fresh write credentials and the saved days."""
    from .week_forms import week_command
    from .work_calendar import calendar_return_url
    from .workweeks import get_holiday_suggestions, missing_holiday_years

    total = ww.effective_hours
    return render(request, "core/daily_entry.html", {
        "ww": ww,
        "form": form,
        "rows": form.rows(),
        "saved_total": total,
        "entered_total": form.entered_total,
        "entered_total_text": ("" if form.entered_total is None
                                else f"{form.entered_total:.2f}"),
        "command": week_command(request, ww, "daily_entry", total),
        "holidays": get_holiday_suggestions(ww),
        "missing_years": missing_holiday_years(ww),
        "calendar_return_url": calendar_return_url(request),
    })


@login_required
def workweek_quick_edit(request, pk):
    """Save the calendar's quick edit of one never-confirmed saved week (M10-007).

    Controls: M10_007_TICKET.md, M10_ROADMAP §Edit week and §Owner decisions
    after the prototypes, DEC-WORK-REVIEW-002, DEC-WORK-MANUAL-009,
    PERMISSIONS.md. The editor itself is rendered in the calendar's Week view;
    this URL is its save target, and the calendar page itself stays GET-only.

    The save is 006's day plan through the atomic week command as a distinct
    ``quick_edit`` operation: the command claims the exact revision first, then
    rechecks eligibility on the claimed row, so a week confirmed elsewhere,
    already in a correction, skipped, invoice-held, issued, reviewed-legacy
    covered or reduced to a weekly total is refused with nothing written. Saving
    never confirms the week. An identical retry replays its own recorded outcome;
    a stale or changed submission is refused and the entered values are kept for
    comparison, never rebased onto a newer revision. Cancel is a link, so it
    cannot write.
    """
    ww = get_object_or_404(
        WorkWeek.objects.select_related("engagement", "engagement__client"), pk=pk,
    )
    from django.core.exceptions import ValidationError
    from .daily_entry import known_day_hours, quick_edit_block_reason
    from .forms import WeekQuickEditForm
    from .week_changes import (
        OP_QUICK_EDIT, WeekChangeConflict, WeekSubmissionReuse, execute_week_change,
    )
    from .work_calendar import calendar_week_url, calendar_return_url, week_editor_url
    from .workweeks import get_holiday_suggestions

    blocked = quick_edit_block_reason(ww)
    if blocked is not None:
        messages.info(request, blocked)
        return redirect("workweek_detail", pk=pk)
    known = known_day_hours(ww)
    holidays = dict(get_holiday_suggestions(ww))
    back = calendar_return_url(request) or calendar_week_url(ww)

    if request.method != "POST":
        # The editor lives in the calendar's Week view; a direct visit is sent
        # there rather than duplicating the page.
        return redirect(week_editor_url(ww))

    meta, fail = _week_metadata_or_fail(request, ww)
    if fail is not None:
        return fail
    if "confirm" in request.POST or "intent" in request.POST:
        from django.http import HttpResponseBadRequest
        return HttpResponseBadRequest("Edit week can only save changes. Nothing was saved.")
    form = WeekQuickEditForm(request.POST, week=ww, known_days=known, holidays=holidays)
    proposal = [
        (row["label"], " · ".join(filter(None, (
            row["hours"].value() or "Blank", row["category"].value(), row["note"].value()
        ))))
        for row in form.rows()
    ]
    if not form.is_valid():
        # An invalid form can also be stale: a value that was unchanged when the
        # page was opened is now a change without a reason. Show the conflict
        # with the attempted values instead of re-rendering them with fresh
        # credentials on the newer revision.
        if meta["expected_revision"] != ww.revision:
            return _render_week_conflict(
                request, ww, action_label="save these day hours",
                proposal=proposal, saved_hours_seen=meta["saved_hours_seen"])
        return _render_week_editor(request, ww, form)
    try:
        result = execute_week_change(
            week_id=ww.pk,
            expected_revision=meta["expected_revision"],
            user=request.user,
            submission_id=meta["submission_id"],
            operation=OP_QUICK_EDIT,
            payload={"days": form.entries},
            source="browser",
            **_week_login_context(request),
        )
    except WeekChangeConflict:
        return _render_week_conflict(
            request, ww, action_label="save these day hours",
            proposal=proposal, saved_hours_seen=meta["saved_hours_seen"])
    except WeekSubmissionReuse:
        _week_changed_retry(request)
        return redirect(back)
    except ValidationError as exc:
        # The command refused the plan (a day outside the week, a changed day
        # without a reason, a domain check on the claimed row) and rolled
        # everything back. The entered values are kept for comparison rather
        # than discarded (M10_007_TICKET.md: "Keep attempted values on validation
        # or conflict"), the same way the day-entry page handles a refused plan.
        # Only a week that genuinely closed for this shortcut leaves the editor.
        # The re-rendered form carries the current saved revision's own
        # credentials, so the attempted values are never resubmitted
        # automatically against a newer revision.
        ww.refresh_from_db()
        if meta["expected_revision"] != ww.revision:
            return _render_week_conflict(
                request, ww, action_label="save these day hours",
                proposal=proposal, saved_hours_seen=meta["saved_hours_seen"])
        blocked = quick_edit_block_reason(ww)
        if blocked is not None:
            messages.error(request, blocked)
            return redirect("workweek_detail", pk=pk)
        if known_day_hours(ww) is None:
            messages.error(request, _week_error_text(exc))
            return redirect(back)
        form.add_error(None, exc)
        return _render_week_editor(request, ww, form)

    new_total = result.week.effective_hours
    label = f"Week {ww.service_start_date}–{ww.service_end_date}"
    if result.unchanged:
        messages.info(request, f"{label}: the hours you entered already match the "
                               "saved week. Nothing was changed and nothing was "
                               "recorded.")
    elif result.replayed:
        messages.info(request, f"{label}: these day hours were already saved. The "
                               "week keeps its saved outcome; nothing was changed "
                               "again.")
    else:
        messages.success(request, f"{label}: day hours saved, {new_total} h. This "
                                  "change applies to this week only, and the week "
                                  "still needs confirmation.")
    # Only a successful Save and leave may follow an in-app navigation.
    # Rebuild a named local route instead of redirecting to raw POST data.
    from urllib.parse import urlsplit
    from django.urls import NoReverseMatch, Resolver404, resolve, reverse
    destination = request.POST.get("leave_for", "")
    if destination.startswith("/") and not destination.startswith("//") and "\\" not in destination:
        target = urlsplit(destination)
        try:
            route = resolve(target.path)
            if route.url_name:
                path = reverse(route.view_name, args=route.args, kwargs=route.kwargs)
                return redirect(target._replace(path=path).geturl())
        except (Resolver404, NoReverseMatch):
            pass
    return redirect(back)


def _render_week_editor(request, ww, form):
    """Re-render the calendar Week view with the editor and the attempted values.

    The selection is the one this form carried back (validated, never a
    caller-supplied URL); without it the page shows the Week view of this week.
    """
    from .work_calendar import calendar_context, calendar_return_state, editor_block

    state = calendar_return_state(request)
    if state is None:
        state = {"view": "week", "date": ww.service_start_date,
                 "client_id": None, "engagement_id": None}
    context = calendar_context(request, state)
    context["editor"] = editor_block(request, ww, form, state)
    return render(request, "core/work_calendar.html", context)


@login_required
def engagement_set_first_week(request, pk):
    """Set the reviewed first expected Monday for an engagement."""
    eng = get_object_or_404(Engagement, pk=pk)
    from .forms import EngagementFirstWeekForm

    if request.method == "POST":
        form = EngagementFirstWeekForm(request.POST)
        if form.is_valid():
            eng.first_expected_week_start = form.cleaned_data["first_expected_week_start"]
            eng.save(update_fields=["first_expected_week_start", "updated_at"])
            messages.success(request, f"First expected week set to {eng.first_expected_week_start}.")
            return redirect("workweek_pending_list")
    else:
        form = EngagementFirstWeekForm()
    return render(request, "core/form_page.html", {
        "title": f"Set first expected week: {eng.client.name} — {eng.description}",
        "form": form,
        "submit_label": "Set first week",
        "cancel_url": "workweek_pending_list",
    })


# --- M2-002: Invoice drafts -------------------------------------------------


def _plain_payment_label(term):
    """Explain existing presets without inventing agreement-specific dates."""
    if term.startswith("net_") and term[4:].isdigit():
        return f"Within {term[4:]} days (Net {term[4:]})"
    return {"due_on_receipt": "When they receive the invoice",
            "eom": "By the end of the month",
            "custom": "On an agreed date"}.get(term, "Payment agreement needs review")


@login_required
def invoice_draft_list(request):
    """List all invoices with a read-only inline history disclosure (UX-I1).

    UX-I1 (M2_M3_UX_INVOICE_HISTORY.md): the relationship text and the expanded
    "Details & history" facts are built from related rows prepared here with
    select_related/prefetch_related, so opening a disclosure issues no per-field
    query. Read-only: this view creates or changes no invoice, PDF, allocation,
    payment or credit.
    """
    from .models import (
        Invoice, InvoicePDF, InvoiceRevision, RetractionRepairAudit,
        InvoiceRateSegment, FundedCorrectionProposal, FUNDED_CORRECTION_CONFIRMED,
    )
    from .invoice_history import (
        build_invoice_history, MAX_INLINE_RETRACTION_REPAIRS, MAX_INLINE_PDF_VERSIONS,
    )
    from django.db.models import Prefetch

    # Bound the inline audit/PDF/revision/credit fetches at the query level
    # (prefetch a capped, ordered queryset) instead of unbounded prefetch then
    # Python slicing. Allocation rows are prefetched so issued snapshot links can
    # validate allocation IDs from cache. Rate segments are prefetched as a
    # current-only set (to_attr) restricted to draft (unfrozen) invoices, so
    # superseded rate history is never pulled and issued rows fetch no segments:
    # issued totals are frozen and only draft estimates consume current segments.
    invoices = (
        Invoice.objects.all()
        .select_related("client", "superseded_by", "replacement_for")
        .prefetch_related(
            Prefetch(
                "allocations__segments",
                queryset=InvoiceRateSegment.objects.filter(
                    is_current=True,
                    allocation__invoice__frozen_total_cents__isnull=True,
                ),
                to_attr="prefetched_current_segments",
            ),
            "purchase_allocations", "mileage_allocations",
            Prefetch("pdf_versions", queryset=InvoicePDF.objects.order_by("-version")[:MAX_INLINE_PDF_VERSIONS + 1], to_attr="prefetched_pdf_versions"),
            Prefetch("retraction_repairs", queryset=RetractionRepairAudit.objects.order_by("-created_at")[:MAX_INLINE_RETRACTION_REPAIRS + 1], to_attr="prefetched_retraction_repairs"),
            Prefetch("revisions", queryset=InvoiceRevision.objects.filter(status="applied").order_by("-created_at")[:1], to_attr="prefetched_applied_revisions"),
            Prefetch("revisions", queryset=InvoiceRevision.objects.order_by("-created_at")[:1], to_attr="prefetched_latest_revision"),
            Prefetch("funded_corrections", queryset=FundedCorrectionProposal.objects.filter(status=FUNDED_CORRECTION_CONFIRMED).order_by("-created_at")[:1], to_attr="prefetched_funded_as_original"),
            Prefetch("funded_correction_of", queryset=FundedCorrectionProposal.objects.filter(status=FUNDED_CORRECTION_CONFIRMED).order_by("-created_at")[:1], to_attr="prefetched_funded_as_replacement"),
        )
        .order_by("-created_at")
    )
    rows = [build_invoice_history(invoice) for invoice in invoices]
    return render(request, "core/invoice_draft_list.html", {"rows": rows})


@login_required
def invoice_draft_create(request):
    """Create a draft invoice for a client."""
    from .models import Invoice, Client
    from .invoices import create_draft

    if request.method == "POST":
        client_id = request.POST.get("client")
        client = get_object_or_404(Client, pk=client_id)
        draft = create_draft(client)
        messages.success(request, f"Draft created for {client.name}.")
        return redirect("invoice_draft_detail", pk=draft.pk)

    clients = Client.objects.filter(is_active=True).order_by("name")
    return render(request, "core/invoice_draft_create.html", {"clients": clients})


@login_required
def invoice_draft_detail(request, pk, terms_form=None):
    """Show a draft invoice with allocations, rate segments, and terms."""
    from .models import Invoice, WorkWeek
    from .invoices import (
        get_selectable_weeks,
        get_reserved_weeks,
        check_rate_staleness,
        resolve_invoice_terms,
        preview_allocation,
        InvoiceServiceError,
    )

    from .purchases import (
        check_purchase_billing_blockers,
        check_purchase_staleness,
        compute_reimbursements_cents,
        get_draft_purchases,
        partition_unbilled_purchases,
    )

    draft = Invoice.objects.select_related("client").filter(pk=pk, status="draft").first()
    if not draft:
        if request.method == "GET" and request.GET.get("via") == "overview":
            messages.info(request, "That draft has changed or been removed. Check the current invoice list.")
            return redirect("invoice_draft_list")
        from django.http import Http404
        raise Http404
    if draft.abandoned_at:
        return redirect("invoice_detail", pk=pk)
    step = "payment" if terms_form is not None else request.GET.get(
        "step", request.session.get(f"invoice_step_{pk}", "work"))
    if step not in ("client", "work", "expenses", "payment"):
        step = "work"
    request.session[f"invoice_step_{pk}"] = step
    allocations = draft.allocations.select_related(
        "work_week", "work_week__engagement"
    ).prefetch_related("segments__rate").order_by("work_week__service_start_date")

    selectable = get_selectable_weeks(draft.client)
    reserved = get_reserved_weeks(draft.client)
    stale = check_rate_staleness(draft)
    terms = resolve_invoice_terms(draft)
    if terms_form is None:
        terms_form = InvoiceDraftTermsForm(initial={
            "payment_term_override": draft.payment_term_override,
            "late_wording_mode": ("omit" if draft.omit_late_wording else
                                  "custom" if draft.late_wording_override else "inherit"),
            "late_wording_override": draft.late_wording_override,
        })

    # M2-003: purchases / reimbursements
    draft_purchases = get_draft_purchases(draft)
    reimbursements_cents = compute_reimbursements_cents(draft)
    purchase_stale = check_purchase_staleness(draft)
    # M5 final blocker: the selectable list only offers purchases the linked expense
    # records still support billing; blocked ones are shown with their reason instead
    # of being hidden. Reserved purchases already on this draft get the same answer.
    unbilled_purchases, blocked_purchases = partition_unbilled_purchases(draft.client)
    purchase_blocked = check_purchase_billing_blockers(draft)

    # Preview for each selectable week
    previews = []
    week_input = request.session.pop(f"invoice_week_input_{pk}", {})
    for ww in selectable:
        try:
            preview = preview_allocation(ww)
            if week_input.get("preview_week") == [str(ww.pk)]:
                from django.http import QueryDict
                posted = QueryDict(mutable=True)
                for name, values in week_input.items():
                    posted.setlist(name, values)
                try:
                    split = _read_rate_split(posted, f"week_{ww.pk}_rate_")
                    preview = preview_allocation(ww, split)
                    preview["reviewed"] = True
                except InvoiceServiceError as error:
                    preview["split_error"] = error.messages[0]
            for segment in preview.get("segments", []):
                field = f"week_{ww.pk}_rate_{segment['key']}"
                hours = segment["allocated_hours"]
                segment["input_hours"] = week_input.get(field, ["" if hours is None else str(hours)])[0]
            previews.append((ww, preview))
        except Exception:
            previews.append((ww, {"error": "Could not compute preview"}))

    from .mileage import get_unbilled_trips, get_draft_trips
    grand_total = draft.total_cents

    return render(request, "core/invoice_draft_detail.html", {
        "draft": draft,
        "step": step,
        "allocations": allocations,
        "selectable": selectable,
        "reserved": reserved,
        "stale": stale,
        "terms": terms,
        "terms_form": terms_form,
        "previews": previews,
        "chosen_week_ids": week_input.get("work_week", []),
        "payment_label": _plain_payment_label(terms["payment_term"]),
        "payment_source_label": {"engagement": "from this service's agreement",
                                 "client": "from the client's agreement",
                                 "business": "from your business defaults",
                                 "invoice_override": "chosen for this invoice",
                                 "preserved_invoice_version": "from the original invoice"}.get(terms["source"], "saved choice"),
        "draft_purchases": draft_purchases,
        "reimbursements_cents": reimbursements_cents,
        "purchase_stale": purchase_stale,
        "unbilled_purchases": unbilled_purchases,
        "blocked_purchases": blocked_purchases,
        "purchase_blocked": purchase_blocked,
        **draft.mileage_summary,
        "total_cents": draft.total_cents,
        "grand_total": grand_total,
        "unbilled_trips": get_unbilled_trips(draft.client),
        "draft_trips": get_draft_trips(draft),
    })


def _read_rate_split(post, prefix):
    """Read one week's explicit hours-per-price fields, keyed by rate + category.

    A blank entry is left out rather than guessed: the caller then reports the
    missing split instead of inventing one. Duplicate or malformed entries fail.
    """
    from .invoices import InvoiceServiceError
    split = {}
    for name, values in post.lists():
        if not name.startswith(prefix):
            continue
        if len(values) != 1:
            raise InvoiceServiceError("Each rate needs exactly one hours entry.")
        if not values[0].strip():
            continue
        try:
            hours = Decimal(values[0])
        except (InvalidOperation, ValueError):
            raise InvoiceServiceError("Enter hours for each rate, including zero if unused.")
        split[name[len(prefix):]] = hours
    return split or None


@login_required
@transaction.atomic
def invoice_draft_add_week(request, pk):
    """Add a confirmed week to a draft invoice.

    Split hours are submitted as explicit named fields, so rate→hours pairing
    never relies on database query ordering. The draft page renders
    week_{week}_rate_{rate}_{category}; the older rate_hours_{rate_id} name is
    still accepted. The category suffix keeps one rate version's regular and
    weekend prices distinct (DEC-WORK-RATE-005).
    """
    from .models import Invoice, WorkWeek
    from .invoices import add_allocation, InvoiceServiceError

    draft = get_object_or_404(Invoice, pk=pk, status="draft")
    if request.method != "POST":
        return redirect("invoice_draft_detail", pk=pk)

    ww_id = request.POST.get("work_week")
    ww = get_object_or_404(WorkWeek, pk=ww_id)

    try:
        owner_hours_split = (_read_rate_split(request.POST, f"week_{ww.pk}_rate_")
                             or _read_rate_split(request.POST, "rate_hours_"))
        add_allocation(draft, ww, owner_hours_split=owner_hours_split)
        messages.success(
            request,
            f"Week {ww.service_start_date}–{ww.service_end_date} added to draft."
        )
    except InvoiceServiceError as e:
        messages.error(request, str(e))
    return redirect("invoice_draft_detail", pk=pk)


@login_required
@transaction.atomic
def invoice_draft_review_stale_rates(request, pk):
    """D4: Owner reviews and applies current rates to this draft (F1 fix).

    Recomputes the draft's rate segments using current rates. Old segments
    are preserved as history (is_current=False). The review acknowledgment
    is set after the recompute succeeds.
    """
    import datetime as _dt
    from .models import Invoice
    from .invoices import recompute_draft_rates, InvoiceServiceError

    draft = get_object_or_404(Invoice, pk=pk, status="draft")
    if request.method != "POST":
        return redirect("invoice_draft_detail", pk=pk)
    try:
        result = recompute_draft_rates(draft)
        # Set acknowledgment after successful recompute
        draft.rate_review_acknowledged_at = _dt.datetime.now(_dt.timezone.utc)
        draft.save(update_fields=["rate_review_acknowledged_at", "updated_at"])
        delta = result["delta_cents"]
        if delta != 0:
            messages.success(
                request,
                f"Rates recomputed. Total changed by ${delta // 100}.{delta % 100:02d} "
                f"(was ${result['before_total_cents'] // 100}.{result['before_total_cents'] % 100:02d}, "
                f"now ${result['after_total_cents'] // 100}.{result['after_total_cents'] % 100:02d})."
            )
        else:
            messages.success(request, "Rates recomputed. No change in totals.")
    except InvoiceServiceError as e:
        messages.error(request, str(e))
    return redirect("invoice_draft_detail", pk=pk)


@login_required
@transaction.atomic
def invoice_draft_set_terms(request, pk):
    """Save reviewed draft-only payment terms and three-way late wording choice."""
    from .models import Invoice

    draft = get_object_or_404(Invoice, pk=pk, status="draft")
    if draft.document_snapshot or draft.abandoned_at:
        return redirect("invoice_revision_edit" if not draft.abandoned_at else "invoice_detail", pk=pk)
    if request.method != "POST":
        return redirect("invoice_draft_detail", pk=pk)

    form = InvoiceDraftTermsForm(request.POST)
    if not form.is_valid():
        return invoice_draft_detail(request, pk, terms_form=form)
    mode = form.cleaned_data["late_wording_mode"]
    draft.payment_term_override = form.cleaned_data["payment_term_override"]
    draft.omit_late_wording = mode == "omit"
    draft.late_wording_override = (
        form.cleaned_data["late_wording_override"] if mode == "custom" else ""
    )
    draft.save(update_fields=["payment_term_override", "omit_late_wording",
                              "late_wording_override", "updated_at"])
    messages.success(request, "Invoice terms updated.")
    if request.POST.get("continue"):
        return redirect("invoice_finalize_review", pk=pk)
    return redirect("invoice_draft_detail", pk=pk)


@login_required
def invoice_draft_select_weeks(request, pk):
    """Reserve a batch of explicitly chosen weeks, all or nothing."""
    from django.db import IntegrityError
    from .models import Invoice, WorkWeek
    from .invoices import add_allocation, InvoiceServiceError

    draft = get_object_or_404(Invoice, pk=pk, status="draft", abandoned_at__isnull=True)
    if request.method != "POST":
        return redirect("invoice_draft_detail", pk=pk)
    ids = list(dict.fromkeys(request.POST.getlist("work_week")))
    if request.POST.get("preview_week"):
        request.session[f"invoice_step_{pk}"] = "work"
        request.session[f"invoice_week_input_{pk}"] = {
            key: values for key, values in request.POST.lists()
            if key in ("work_week", "preview_week") or key.startswith("week_")
        }
        return redirect("invoice_draft_detail", pk=pk)
    if not ids and request.POST.get("continue"):
        request.session[f"invoice_step_{pk}"] = "expenses"
        return redirect("invoice_draft_detail", pk=pk)
    try:
        if not ids:
            raise InvoiceServiceError("Choose at least one week to include.")
        with transaction.atomic():
            for week_id in ids:
                week = get_object_or_404(WorkWeek, pk=week_id)
                split = _read_rate_split(request.POST, f"week_{week.pk}_rate_")
                add_allocation(draft, week, owner_hours_split=split or None)
        messages.success(request, f"Added {len(ids)} week(s) to your invoice.")
        if request.POST.get("continue"):
            request.session[f"invoice_step_{pk}"] = "expenses"
    except (InvoiceServiceError, IntegrityError) as exc:
        if isinstance(exc, IntegrityError):
            exc = "A week was just added elsewhere. No weeks were added; review the available work."
        messages.error(request, str(exc))
        request.session[f"invoice_step_{pk}"] = "work"
        request.session[f"invoice_week_input_{pk}"] = {
            key: values for key, values in request.POST.lists()
            if key == "work_week" or key.startswith("week_")
        }
    return redirect("invoice_draft_detail", pk=pk)


@login_required
def invoice_draft_select_expenses(request, pk):
    """Save optional purchases and mileage support together before continuing."""
    from django.db import IntegrityError
    from .models import Invoice, ReimbursablePurchase, MileageTrip
    from .purchases import allocate_purchases_to_draft, PurchaseServiceError
    from .mileage import allocate_trips_to_draft, MileageServiceError
    draft = get_object_or_404(Invoice, pk=pk, status="draft", abandoned_at__isnull=True)
    if request.method == "POST":
        try:
            with transaction.atomic():
                purchases = [get_object_or_404(ReimbursablePurchase, pk=value)
                             for value in dict.fromkeys(request.POST.getlist("purchase"))]
                trips = [get_object_or_404(MileageTrip, pk=value)
                         for value in dict.fromkeys(request.POST.getlist("trip"))]
                if purchases:
                    allocate_purchases_to_draft(draft, purchases)
                if trips:
                    allocate_trips_to_draft(draft, trips)
                bill = {}
                for choice in request.POST.getlist("bill_trip"):
                    key, _, rate = choice.partition(":")
                    if not key.isdecimal() or len(key) > 18:
                        raise MileageServiceError("Invalid trip selection.")
                    bill[int(key)] = rate
                if bill:
                    selected = list(MileageTrip.objects.filter(pk__in=bill, client=draft.client))
                    if len(selected) != len(bill):
                        raise MileageServiceError("Review the selected trips for this client.")
                    allocate_trips_to_draft(draft, selected, bill=bill)
            messages.success(request, "Expense and mileage choices saved.")
            if request.POST.get("continue"):
                request.session[f"invoice_step_{pk}"] = "payment"
        except (PurchaseServiceError, MileageServiceError, IntegrityError) as exc:
            message = "An item was just reserved elsewhere. Review the available expenses." if isinstance(exc, IntegrityError) else str(exc)
            messages.error(request, message)
            request.session[f"invoice_step_{pk}"] = "expenses"
    return redirect("invoice_draft_detail", pk=pk)


@login_required
@transaction.atomic
def invoice_draft_remove_item(request, pk):
    """Release an ordinary, never-issued draft selection; keep sources intact."""
    from .models import Invoice
    draft = get_object_or_404(Invoice, pk=pk, status="draft", abandoned_at__isnull=True)
    if request.method == "POST":
        if draft.replacement_for_id or draft.document_snapshot or draft.number:
            messages.error(request, "Use Correct selected work or sources for a replacement invoice.")
        else:
            relation = {"work": "allocations", "purchase": "purchase_allocations",
                        "trip": "mileage_allocations"}.get(request.POST.get("kind"))
            if relation:
                allocation = get_object_or_404(getattr(draft, relation), pk=request.POST.get("item"))
                allocation.delete()
                messages.success(request, "Removed from this draft. The original record is unchanged.")
    return redirect("invoice_draft_detail", pk=pk)


@login_required
@transaction.atomic
def invoice_draft_abandon(request, pk):
    """Abandon a draft invoice, releasing all its week allocations."""
    from .models import Invoice
    from .invoices import abandon_draft, InvoiceServiceError

    draft = get_object_or_404(Invoice, pk=pk)
    if request.method != "POST":
        return redirect("invoice_draft_detail", pk=pk)

    try:
        client_name = draft.client.name
        abandon_draft(draft)
        messages.success(request, f"Draft for {client_name} abandoned. Weeks and purchases released.")
    except InvoiceServiceError as e:
        messages.error(request, str(e))
    return redirect("invoice_draft_list")


# --- M2-003: Purchases and receipts -----------------------------------------


@login_required
def purchase_list(request):
    """List all purchases grouped by client with their billing status.

    A purchase whose own linked expense records no longer support billing is marked
    here with the reason, instead of looking like an ordinary billable purchase. The
    reason is the same one the billing guard enforces; listing it writes nothing.
    """
    from .expense_visibility import blocked_purchase_facts
    from .models import Client, ReimbursablePurchase

    purchases = (
        ReimbursablePurchase.objects
        .select_related("client", "engagement")
        .prefetch_related("allocations__invoice", "receipts")
        .order_by("-purchase_date", "-created_at")
    )
    blocked = blocked_purchase_facts(purchases)
    grouped = {}
    order = []
    for p in purchases:
        p.billing_blocker = blocked.get(p.pk)
        if p.client_id not in grouped:
            grouped[p.client_id] = {"client": p.client, "purchases": []}
            order.append(grouped[p.client_id])
        grouped[p.client_id]["purchases"].append(p)
    return render(request, "core/purchase_list.html", {
        "groups": order,
        "total_count": len(purchases),
        "blocked_count": len(blocked),
    })


@login_required
@transaction.atomic
def purchase_create(request):
    """Capture a dated client purchase (no ledger posting)."""
    from .purchases import PurchaseServiceError, create_purchase

    form = PurchaseCreateForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            purchase = create_purchase(
                client=form.cleaned_data["client"],
                purchase_date=form.cleaned_data["purchase_date"],
                description=form.cleaned_data["description"],
                amount_cents=form.cleaned_data["amount_cents"],
                engagement=form.cleaned_data.get("engagement"),
                vendor=form.cleaned_data.get("vendor", ""),
                business_purpose=form.cleaned_data.get("business_purpose", ""),
                payment_source_hint=form.cleaned_data.get("payment_source_hint", ""),
            )
            # M5-003 common identity: every new purchase gets exactly one
            # shared ExpenseCapture inside this same atomic view.
            from .expenses import ensure_capture_for_purchase
            ensure_capture_for_purchase(purchase)
            messages.success(request, f"Purchase captured for {purchase.client.name}.")
            return redirect("purchase_detail", pk=purchase.pk)
        except PurchaseServiceError as e:
            messages.error(request, str(e))
    return render(request, "core/purchase_create.html", {"form": form})


@login_required
def purchase_detail(request, pk):
    """Show a purchase with receipt status, hash check, billing state, and correction history.

    M5-006 visibility: the same page also shows the linked expense side of this
    purchase — the capture, the reviewed split, every recorded vendor refund and every
    auditable expense correction — and, when the linked expense records no longer
    support billing this purchase as a wholly business recharge, the exact reason the
    billing guard refuses it. Those are the recorded rows read through the same
    read-only services the guards use; the purchase, its issued invoice and its PDF are
    left exactly as they are.
    """
    from .expense_visibility import purchase_expense_facts
    from .models import ReceiptDocument, ReimbursablePurchase, PurchaseCorrection
    from .purchases import verify_receipt_hash

    purchase = get_object_or_404(
        ReimbursablePurchase.objects.select_related("client", "engagement"),
        pk=pk,
    )
    # Current receipt (latest is_current=True)
    receipt = ReceiptDocument.objects.filter(purchase=purchase, is_current=True).first()
    # All receipt revisions (history)
    receipt_history = ReceiptDocument.objects.filter(purchase=purchase).order_by("-uploaded_at")
    hash_ok = None
    if receipt:
        try:
            hash_ok = verify_receipt_hash(receipt)
        except Exception:
            hash_ok = False
    allocations = purchase.allocations.select_related("invoice").all()
    corrections = purchase.corrections.all()  # R5: correction history
    from .expense_reimbursements import get_purchase_recovery
    recovery = get_purchase_recovery(purchase)
    expense = purchase_expense_facts(purchase)
    return render(request, "core/purchase_detail.html", {
        "purchase": purchase,
        "receipt": receipt,
        "receipt_history": receipt_history,
        "hash_ok": hash_ok,
        "allocations": allocations,
        "corrections": corrections,
        "recovery": recovery,
        "expense_capture": expense["capture"] if expense else None,
        "expense_review": expense["review"] if expense else None,
        "expense_refund_state": expense["refund_state"] if expense else None,
        "expense_billing_review": expense["billing_review_required"] if expense else False,
        "expense_corrections": expense["corrections"] if expense else [],
        "billing_blocker": expense["billing_blocker"] if expense else None,
        "issued_billing": expense["issued_billing"] if expense else [],
    })


@login_required
@transaction.atomic
def purchase_upload_receipt(request, pk):
    """Upload (or replace) the receipt for a purchase."""
    from .models import ReimbursablePurchase
    from .purchases import PurchaseServiceError, upload_receipt

    purchase = get_object_or_404(ReimbursablePurchase, pk=pk)
    if request.method != "POST":
        return redirect("purchase_detail", pk=pk)
    form = ReceiptUploadForm(request.POST, request.FILES)
    if form.is_valid():
        f = form.cleaned_data["receipt_file"]
        try:
            upload_receipt(purchase, f.read(), f.name, f.content_type)
            messages.success(
                request,
                "Receipt uploaded and stored; its SHA-256 fingerprint was recorded "
                "so later downloads can be checked against it.",
            )
        except PurchaseServiceError as e:
            messages.error(request, str(e))
    else:
        for field, errs in form.errors.items():
            for e in errs:
                messages.error(request, e)
    return redirect("purchase_detail", pk=pk)


@login_required
def receipt_download(request, pk):
    """Serve a stored receipt only after owner authentication."""
    from .models import ReceiptDocument
    from .purchases import PurchaseServiceError, receipt_bytes

    receipt = get_object_or_404(ReceiptDocument, pk=pk)
    try:
        data = receipt_bytes(receipt)
    except PurchaseServiceError as e:
        messages.error(request, str(e))
        return redirect("home")
    return FileResponse(
        io.BytesIO(data),
        as_attachment=True,
        filename=receipt.filename,
        content_type=receipt.content_type,
    )


@login_required
@transaction.atomic
def invoice_draft_add_purchase(request, pk):
    """Reserve selected purchases for a draft invoice (one grouped line)."""
    from .models import Invoice, ReimbursablePurchase
    from .purchases import PurchaseServiceError, allocate_purchases_to_draft

    draft = get_object_or_404(Invoice, pk=pk, status="draft")
    if request.method != "POST":
        return redirect("invoice_draft_detail", pk=pk)
    ids = request.POST.getlist("purchase")
    purchases = list(ReimbursablePurchase.objects.filter(id__in=ids))
    if not purchases:
        messages.error(request, "Select at least one purchase to add.")
        return redirect("invoice_draft_detail", pk=pk)
    try:
        allocate_purchases_to_draft(draft, purchases)
        messages.success(request, f"{len(purchases)} purchase(s) added to draft.")
    except PurchaseServiceError as e:
        messages.error(request, str(e))
    return redirect("invoice_draft_detail", pk=pk)


# --- M2-004: Personal Vehicle Mileage -----------------------------------------


@login_required
def mileage_rates(request, pk):
    from .forms import MileageRateForm
    from .mileage import IRS_BUSINESS
    from django.db import IntegrityError

    engagement = get_object_or_404(Engagement, pk=pk)
    form = MileageRateForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        rate = form.save(commit=False)
        rate.engagement = engagement
        try:
            with transaction.atomic():
                rate.save()
        except IntegrityError:
            form.add_error("effective", "This engagement already has a rate starting that day.")
        else:
            messages.success(request, "Mileage terms saved. Existing invoice selections are unchanged.")
            return redirect("mileage_rates", pk=pk)
    return render(request, "core/mileage_rates.html", {
        "engagement": engagement, "form": form, "periods": IRS_BUSINESS,
    })


@login_required
def mileage_trip_list(request):
    """List all mileage trips grouped by client with billing status.

    Rate-dependent billing is OPEN-MILE-001: show Rate pending,
    omit billable amounts.
    """
    from .models import MileageTrip

    trips = (
        MileageTrip.objects
        .select_related("client", "engagement")
        .prefetch_related("allocations__invoice", "engagement__mileage_rates")
        .order_by("-trip_date", "-created_at")
    )
    grouped = {}
    order = []
    for t in trips:
        if t.client_id not in grouped:
            grouped[t.client_id] = {"client": t.client, "trips": []}
            order.append(grouped[t.client_id])
        grouped[t.client_id]["trips"].append(t)
    return render(request, "core/mileage_trip_list.html", {
        "groups": order,
        "total_count": len(trips),
        "rate_pending": True,  # OPEN-MILE-001
    })


@login_required
@transaction.atomic
def mileage_trip_create(request):
    """Capture a mileage trip (no rate/amount)."""
    from .forms import MileageTripForm

    form = MileageTripForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        trip = form.save()
        messages.success(request, f"Trip captured: {trip.start_location} → {trip.destination} ({trip.entered_miles} mi).")
        return redirect("mileage_trip_list")
    return render(request, "core/mileage_trip_create.html", {"form": form})


@login_required
def mileage_trip_detail(request, pk):
    """Show a trip with odometer consistency and billing status."""
    from .models import MileageTrip

    trip = get_object_or_404(
        MileageTrip.objects.select_related("client", "engagement"),
        pk=pk,
    )
    allocations = trip.allocations.select_related("invoice").all()
    odometer_diff = trip.odometer_difference
    odometer_mismatch = (
        odometer_diff is not None
        and trip.entered_miles is not None
        and abs(odometer_diff - trip.entered_miles) > Decimal("0.01")
    )
    return render(request, "core/mileage_trip_detail.html", {
        "trip": trip,
        "allocations": allocations,
        "odometer_diff": odometer_diff,
        "odometer_mismatch": odometer_mismatch,
        "rate_pending": True,  # OPEN-MILE-001
    })


@login_required
@transaction.atomic
def invoice_draft_add_trips(request, pk):
    """F4: Select trips and reserve them for a draft invoice."""
    from .models import Invoice, MileageTrip
    from .mileage import MileageServiceError, allocate_trips_to_draft

    draft = get_object_or_404(Invoice, pk=pk, status="draft")
    if request.method != "POST":
        return redirect("invoice_draft_detail", pk=pk)
    ids = request.POST.getlist("trip")
    trips = list(MileageTrip.objects.filter(id__in=ids))
    if not trips:
        messages.error(request, "Select at least one trip to add.")
        return redirect("invoice_draft_detail", pk=pk)
    try:
        allocate_trips_to_draft(draft, trips)
        messages.success(request, f"{len(trips)} trip(s) added as support only.")
    except MileageServiceError as e:
        messages.error(request, str(e))
    return redirect("invoice_draft_detail", pk=pk)


@login_required
def invoice_draft_mileage_support(request, pk):
    """F4: Show selected trips as a separate mileage support view.

    Show saved pricing separately from support-only trips.
    """
    from .models import Invoice, MileageTripAllocation

    draft = get_object_or_404(Invoice, pk=pk)
    allocations = (
        MileageTripAllocation.objects.filter(invoice=draft)
        .select_related("trip", "trip__client", "trip__engagement")
        .order_by("trip__trip_date")
    )
    total_miles = sum((a.entered_miles_snapshot for a in allocations), Decimal("0"))
    for a in allocations:
        if a.pricing:
            a.exact_amount = format(a.entered_miles_snapshot * Decimal(a.pricing["rate"]), "f")
    return render(request, "core/invoice_draft_mileage_support.html", {
        "draft": draft,
        "allocations": allocations,
        "total_miles": total_miles,
        "rate_pending": not any(a.pricing for a in allocations),
    })


# --- W8a: Holiday Calendar Settings (OPM onboarding/manual refresh) ----------

_PREVIEW_STASH_KEY = "w8a_opm_preview"


def _stashed_preview(request, preview: dict):
    """Store a fetch preview in the session so Accept/Reject can act on it."""
    entries = [(y, d.isoformat(), n) for (y, d, n) in preview["entries"]]
    request.session[_PREVIEW_STASH_KEY] = {
        "source": preview.get("source", "opm"),
        "entries": entries,
    }


def _get_stashed_preview(request):
    """Read the stashed preview without removing it (for display on GET/after-fetch)."""
    data = request.session.get(_PREVIEW_STASH_KEY)
    if not isinstance(data, dict) or "entries" not in data:
        return []
    import datetime as _dt
    out = []
    for item in data["entries"]:
        try:
            y, d_iso, name = item
            out.append((int(y), _dt.date.fromisoformat(d_iso), str(name)))
        except Exception:
            continue
    return out


def _clear_stashed_preview(request):
    """Remove the stashed preview (after accept or reject)."""
    request.session[_PREVIEW_STASH_KEY] = None


@login_required
def holiday_calendar_settings(request):
    """W8a: owner-controlled OPM holiday calendar (opt-in fetch / preview / accept).

    Second-round finding 3. Replaces the old "edit core/holidays.py by hand"
    instructions with a real settings workflow:

      * First-launch OPT-IN (OpmFetchChoice): no OPM request before an explicit choice.
      * Manual refresh: owner clicks Refresh -> fetch_opm_preview parses the .ics into a
        PREVIEW only (nothing persisted).
      * Accept / Reject: accept persists AcceptedHolidayCalendar + entries (source, last
        successful refresh, year coverage) so it survives RESTART; reject/failure preserves
        the prior usable calendar. Advisory only — never modifies hours.
    """
    import datetime as _dt
    from . import holiday_calendar as hc
    from .holidays import available_years, holidays_in_week, year_has_holidays

    choice = hc.get_or_create_fetch_choice()  # pending until the owner chooses
    cal = hc.current_calendar()

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip().lower()
        try:
            if action == "opm-accept-onboarding":
                hc.get_or_create_fetch_choice(hc.OPM_CHOICE_ACCEPTED)
                messages.success(request, "Onboarding accepted. You can now refresh from OPM.")
            elif action == "decline-onboarding":
                hc.get_or_create_fetch_choice(hc.OPM_CHOICE_DECLINED)
                messages.info(
                    request,
                    "OK — the bundled offline calendar will be used (advisory only).",
                )
            elif action == "fetch":
                preview = hc.fetch_opm_preview()
                _stashed_preview(request, preview)
                messages.success(
                    request,
                    f"Fetched {len(preview['entries'])} holiday entries from OPM. Review and accept to save.",
                )
            elif action == "accept":
                entries = _get_stashed_preview(request)
                if not entries:
                    messages.error(
                        request,
                        "Nothing to accept. Refresh from OPM first (or paste .ics data).",
                    )
                else:
                    cal = hc.accept_calendar(hc.CALENDAR_SOURCE_OPM, entries)
                    _clear_stashed_preview(request)
                    messages.success(request, f"Accepted {len(entries)} holidays. Saved across restarts.")
            elif action == "reject":
                hc.reject_calendar()
                _clear_stashed_preview(request)
                messages.info(request, "Preview rejected — the previous calendar was kept.")
        except (hc.IcsParseError, hc.OpmFetchChoiceError) as e:
            if action == "fetch":
                _clear_stashed_preview(request)
            messages.error(request, str(e))

    # Refresh context after any action.
    choice = hc.get_or_create_fetch_choice()
    cal = hc.current_calendar()

    current_year = _dt.date.today().year
    bundled_years = available_years()
    accepted_years = hc.calendar_years(cal)
    covered_years = sorted(set(bundled_years) | set(accepted_years))
    missing_years = [y for y in range(current_year - 1, current_year + 3) if y not in covered_years]

    # Current-year holidays: prefer the accepted OPM calendar; fall back to bundled.
    if cal is not None and any(e.year == current_year for e in cal.entries.all()):
        current_holidays = sorted(
            [(e.date, e.name) for e in cal.entries.filter(year=current_year)],
            key=lambda t: (t[0], t[1]),
        )
    else:
        current_holidays = holidays_in_week(
            _dt.date(current_year, 1, 1), _dt.date(current_year, 12, 31)
        ) if year_has_holidays(current_year) else []

    # Preview from the most recent fetch (still stashed until accepted/rejected).
    preview_entries = _get_stashed_preview(request)

    return render(request, "core/holiday_calendar.html", {
        "covered_years": covered_years,
        "missing_years": missing_years,
        "current_year": current_year,
        "current_holidays": current_holidays,
        # W8a context (new fields used by the template)
        "opm_choice": choice.choice,
        "onboarding_done": hc.onboarding_accepted() or choice.choice == hc.OPM_CHOICE_DECLINED,
        "accepted_calendar": cal,
        "accepted_years": accepted_years,
        "last_refresh": cal.last_successful_refresh if cal else None,
        "preview_entries": preview_entries,
        "calendar_diff": hc.calendar_diff(preview_entries) if preview_entries else None,
    })


# --- M2-005: Finalization, PDF, Submission ------------------------------------


@login_required
def invoice_finalize_review(request, pk, due_date_input=None):
    """Finalization review: show complete preview before confirming."""
    from .models import Invoice
    from .finalize import get_next_number_preview
    from .invoices import resolve_invoice_terms, suggest_payment_deadline, InvoiceServiceError
    from django.utils import timezone

    draft = get_object_or_404(Invoice, pk=pk, status="draft")
    issue_date = timezone.localdate()
    year = issue_date.year
    next_number = get_next_number_preview(year)

    try:
        terms = resolve_invoice_terms(draft)
    except InvoiceServiceError:
        terms = {"payment_term": "unresolved", "late_wording": "", "source": "error"}

    suggested_deadline = draft.due_date or suggest_payment_deadline(terms["payment_term"], issue_date)
    deadline_value = due_date_input if due_date_input is not None else (
        suggested_deadline.isoformat() if suggested_deadline else "")

    return render(request, "core/invoice_finalize_review.html", {
        "draft": draft,
        "payment_label": _plain_payment_label(terms["payment_term"]),
        "deadline_value": deadline_value,
        "deadline_basis": ("The existing invoice deadline is kept. Change it if your client agreed to a different date."
                           if draft.due_date else
                           "Suggested from the invoice date and payment agreement. Net terms count calendar days; change this date if your agreement differs."
                           if suggested_deadline else
                           "Choose the payment deadline agreed with your client."),
        "next_number": next_number,
        "issue_date": issue_date,
        "business": Business.objects.first(),
        "terms": terms,
        "service_cents": draft.service_cents,
        **draft.mileage_summary,
        "reimbursements_cents": draft.reimbursements_cents,
        "total_cents": draft.total_cents,
        "allocations": draft.allocations.select_related("work_week").all(),
        "purchase_allocations": draft.purchase_allocations.select_related("purchase").all(),
        "mileage_allocations": draft.mileage_allocations.select_related("trip").all(),
    })


@login_required
def invoice_finalize_confirm(request, pk):
    """Confirm finalization: reserve number, freeze snapshot, render PDF.

    DEC-M2-DUE-001 (finding 5): the owner explicitly confirms the actual due
    date from that client's agreement. Invalid or missing input is rejected
    with a clear form error — we never invent a due date.
    """
    import datetime as _dt
    from .models import Invoice
    from .finalize import finalize_invoice, FinalizeServiceError
    from .invoices import resolve_invoice_terms, suggest_payment_deadline, InvoiceServiceError
    from django.utils import timezone

    draft = get_object_or_404(Invoice, pk=pk, status="draft")
    if request.method != "POST":
        return redirect("invoice_finalize_review", pk=pk)

    due_date_str = (request.POST.get("due_date") or "").strip()
    try:
        due_date = _dt.date.fromisoformat(due_date_str)
    except (ValueError, TypeError):
        # F5: never substitute a default. Reject and re-show the review form.
        messages.error(
            request,
            "A valid due date is required. Enter the exact date from this "
            "client's agreement (YYYY-MM-DD). The invoice was NOT finalized."
        )
        return invoice_finalize_review(request, pk, due_date_input=due_date_str)

    # M2 PDF deadline gate (M2_M3_CLOSEOUT.md): the owner confirmed this exact
    # deadline from the client agreement. Record provenance when it does not
    # match the deadline implied by the saved payment-term wording, so the
    # issued PDF shows only the explicit payment deadline. Saved terms are kept.
    try:
        terms = resolve_invoice_terms(draft)
    except InvoiceServiceError:
        terms = {"payment_term": "unresolved", "late_wording": "", "source": "error"}
    suggested = suggest_payment_deadline(terms["payment_term"], timezone.localdate())
    due_date_override = bool(suggested) and due_date != suggested

    try:
        invoice = finalize_invoice(draft, due_date, due_date_override=due_date_override)
        messages.success(
            request,
            f"Invoice finalized as {invoice.number}. "
            f"Total: ${invoice.frozen_total_cents / 100:.2f}."
        )
        return redirect("invoice_detail", pk=invoice.pk)
    except FinalizeServiceError as e:
        messages.error(request, str(e))
        return redirect("invoice_finalize_review", pk=pk)


@login_required
def invoice_work_correction(request, pk):
    from .billing_views import revision_edit
    return revision_edit(request, pk)


@login_required
def invoice_detail(request, pk):
    """Show a finalized/submitted invoice with its PDF and history."""
    from .models import Invoice
    from .invoice_work_links import resolve_work_links

    invoice = get_object_or_404(Invoice, pk=pk)
    pdf_versions = invoice.pdf_versions.order_by("-version").all()
    snapshot = invoice.document_snapshot or {}
    work_links = resolve_work_links(invoice, snapshot)
    from .models import FUNDED_CORRECTION_OPEN, RetractionRepairAudit
    from .payments import active_exposure_cents
    from .corrections import _validate_retraction_chronology, CorrectionServiceError
    open_funded = invoice.funded_corrections.filter(status=FUNDED_CORRECTION_OPEN).order_by("-created_at")
    # O4: expose the read-only repair audit and whether the current retraction
    # evidence is invalid, so the owner can see the correction history and only
    # the repair action that actually applies (no dead-end link on valid evidence).
    retraction_repairs = RetractionRepairAudit.objects.filter(invoice=invoice).order_by("-created_at")
    retraction_evidence_invalid = False
    if invoice.status == INVOICE_STATUS_SUBMITTED and invoice.retracted_at is not None:
        try:
            _validate_retraction_chronology(invoice, invoice.retracted_at)
        except CorrectionServiceError:
            retraction_evidence_invalid = True
    return render(request, "core/invoice_detail.html", {
        "invoice": invoice,
        "pdf_versions": pdf_versions,
        "service_cents": invoice.frozen_service_cents if invoice.frozen_service_cents is not None else invoice.service_cents,
        "reimbursements_cents": invoice.frozen_reimbursements_cents if invoice.frozen_reimbursements_cents is not None else invoice.reimbursements_cents,
        "total_cents": invoice.frozen_total_cents if invoice.frozen_total_cents is not None else invoice.total_cents,
        "work_links": work_links,
        "open_funded_corrections": open_funded,
        "has_payments": active_exposure_cents(invoice) > 0,
        "retraction_repairs": retraction_repairs,
        "retraction_evidence_invalid": retraction_evidence_invalid,
    })


@login_required
@require_GET
def receivables(request):
    """M3-001 owner Receivables page: awaiting submission, open submitted
    (aged), paid, historical/corrected, and the legacy reconstruction queue.

    Read-only (R5): opening this page creates no receipt, payment, journal
    entry, or state transition. Aging uses an explicit as-of date.
    """
    import datetime as _dt

    from .receivables import build_receivables
    from django.utils import timezone

    as_of_param = (request.GET.get("as_of") or "").strip()
    as_of = timezone.localdate()
    if as_of_param:
        try:
            as_of = _dt.date.fromisoformat(as_of_param)
        except ValueError:
            messages.error(request, "As-of date must be YYYY-MM-DD. Showing today.")

    data = build_receivables(as_of)
    from .funded_corrections import open_funded_corrections
    data["pending_funded_corrections"] = list(open_funded_corrections())
    return render(request, "core/receivables.html", data)


@login_required
def invoice_pdf_download(request, pk):
    """Serve the current invoice PDF (auth-gated)."""
    from .models import Invoice
    from .finalize import get_pdf_bytes, FinalizeServiceError

    invoice = get_object_or_404(Invoice, pk=pk)
    if not invoice.number:
        messages.error(request, "This invoice has no PDF (still a draft).")
        return redirect("invoice_detail", pk=pk)
    try:
        version = request.GET.get("version")
        if version is not None and (not version.isdigit() or int(version) < 1):
            raise FinalizeServiceError("Invalid PDF version.")
        data, content_type, filename = get_pdf_bytes(invoice, int(version) if version else None)
    except FinalizeServiceError as e:
        messages.error(request, str(e))
        return redirect("invoice_detail", pk=pk)
    return FileResponse(
        io.BytesIO(data),
        as_attachment=True,
        filename=filename,
        content_type=content_type,
    )


@login_required
def invoice_receipts_download(request, pk):
    from .models import Invoice
    from .invoice_packets import build_invoice_packet, InvoicePacketError
    invoice = get_object_or_404(Invoice, pk=pk)
    version = request.GET.get("version")
    try:
        if version is not None and (not version.isdigit() or int(version) < 1):
            raise InvoicePacketError("Invalid PDF version.")
        data, filename = build_invoice_packet(invoice, int(version) if version else None)
    except InvoicePacketError as exc:
        messages.error(request, str(exc))
        return redirect("invoice_detail", pk=pk)
    return FileResponse(io.BytesIO(data), as_attachment=True, filename=filename, content_type="application/pdf")


@login_required
@transaction.atomic
def invoice_mark_submitted(request, pk):
    """Record manual Bill.com submission of the current PDF."""
    from .models import Invoice
    from .finalize import mark_submitted, FinalizeServiceError

    invoice = get_object_or_404(Invoice, pk=pk)
    if request.method != "POST":
        return redirect("invoice_detail", pk=pk)

    reference = request.POST.get("submission_reference", "").strip()
    try:
        mark_submitted(invoice, reference)
        messages.success(
            request,
            f"Invoice {invoice.number} marked as submitted (v{invoice.submitted_pdf_version})."
        )
    except FinalizeServiceError as e:
        messages.error(request, str(e))
    return redirect("invoice_detail", pk=pk)


@login_required
@transaction.atomic
def invoice_create_replacement(request, pk):
    """Owner-facing replacement flow for a SUBMITTED invoice (second-round F2).

    GET  -> review form: shows the original's frozen totals and requires the
            owner to enter the external retraction date + reference. If no
            retraction has been recorded yet, record it; then create a prefilled
            DRAFT replacement with the source lines moved onto it (the weeks /
            purchases / trips stay reserved against this correction chain).
    POST -> apply (same as GET but executes).

    The original stays SUBMITTED and is marked superseded_by for active-
    receivable summaries; its number/PDF/retraction evidence are preserved.
    The replacement receives the next new YYYY-NNN number only when finalized.
    """
    from .models import Invoice
    from .corrections import record_retraction, create_replacement, require_unpaid, CorrectionServiceError
    from django.utils import timezone

    invoice = get_object_or_404(Invoice, pk=pk)

    if invoice.status != INVOICE_STATUS_SUBMITTED:
        messages.error(
            request,
            "Only a submitted invoice can be replaced. Use the unsubmitted "
            "correction path (correct-work) instead.",
        )
        return redirect("invoice_detail", pk=invoice.pk)

    # F1: the ordinary (unpaid) replacement flow must never record retraction
    # evidence on an invoice that currently has active payment exposure. The
    # unpaid guard is checked against the fresh database row before any evidence
    # write, on both GET and POST, so a payment that arrives after the review
    # form was opened cannot withdraw a funded invoice out of active
    # receivables. Funded invoices are guided to their explicit funded-correction
    # review, which records its own durable external retraction (M3_004 design
    # 1-2, M2_006 C7). No evidence, invoice state, balance, payment, number or
    # source reservation is touched on this redirect.
    try:
        require_unpaid(invoice)
    except CorrectionServiceError as exc:
        messages.error(request, str(exc))
        return redirect("funded_correction_review", pk=invoice.pk)

    form = RetractionForm(request.POST or None, initial={
        "retraction_date": f"{timezone.localdate().isoformat()}T12:00",
    })

    if request.method == "POST" and form.is_valid():
        try:
            # Retraction is a durable structured fact (third-round R2/R7): only
            # the first POST records it. A repeated/rejected POST must leave the
            # existing retraction date, reference, and history unchanged.
            if invoice.retracted_at is None:
                record_retraction(invoice, form.cleaned_data["retraction_date"], form.cleaned_data["reference"])
            replacement = create_replacement(invoice, timezone.localdate())
        except CorrectionServiceError as e:
            # O2: a chronology rejection re-renders the BOUND form so the owner's
            # typed date/reference are preserved and the useful error is shown;
            # nothing is written and the owner is not bounced to a blank form.
            form.add_error(None, str(e))
        else:
            messages.success(
                request,
                f"Replacement draft created for {invoice.number}. "
                "Review the prefilled lines and finalize it when ready — it will "
                "receive the next available number.",
            )
            return redirect("invoice_draft_detail", pk=replacement.pk)

    # Invalid local times stay on this page with a field error; no evidence is written.
    return render(request, "core/invoice_create_replacement.html", {
        "invoice": invoice,
        "original_number": invoice.number,
        "form": form,
        "frozen_total_cents": invoice.frozen_total_cents,
    })


@login_required
def invoice_retract_repair(request, pk):
    """Audited repair of an already-invalid saved retraction (owner remediation 2026-10-11).

    This is an explicit owner action, never an automatic migration. It is only
    permitted for a submitted invoice whose current retraction evidence is
    chronologically invalid and whose linked replacement (if any) is still an
    unissued draft with no confirmed funded correction. The original evidence is
    preserved in a RetractionRepairAudit row and the corrected evidence is
    validated by the shared chronology guard; nothing is overwritten silently.
    """
    from .corrections import repair_retraction, CorrectionServiceError, _validate_retraction_chronology
    from .models import RetractionRepairAudit, Invoice

    invoice = get_object_or_404(Invoice, pk=pk)

    # Only offered where a repair could apply: submitted, retracted, and the
    # current evidence is invalid. Valid evidence is immutable.
    evidence_invalid = False
    if invoice.status == INVOICE_STATUS_SUBMITTED and invoice.retracted_at is not None:
        try:
            _validate_retraction_chronology(invoice, invoice.retracted_at)
        except CorrectionServiceError:
            evidence_invalid = True

    if not evidence_invalid:
        messages.error(
            request,
            "No retraction repair is available: the recorded retraction is valid "
            "or this invoice has no retraction to repair.",
        )
        return redirect("invoice_detail", pk=invoice.pk)

    if request.method == "POST":
        form = RetractionRepairForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            try:
                repair_retraction(
                    invoice,
                    data["corrected_date"],
                    reference=data["reference"],
                    reason=data["reason"],
                    actor=request.user.get_username() or "owner",
                )
            except CorrectionServiceError as exc:
                # O2: re-render the BOUND form so the owner's typed correction is
                # preserved alongside the error; no redirect to a blank form.
                form.add_error(None, str(exc))
            else:
                messages.success(
                    request,
                    "Retraction evidence repaired with an audited history entry. "
                    "The original evidence is preserved.",
                )
                return redirect("invoice_detail", pk=invoice.pk)
    else:
        form = RetractionRepairForm()

    return render(request, "core/invoice_retract_repair.html", {
        "invoice": invoice,
        "form": form,
        "repairs": RetractionRepairAudit.objects.filter(invoice=invoice),
    })


# --- M5-001: Expense capture and evidence --------------------------------------
# Controlling documents: M5_ROADMAP.md (First dispatch draft — M5-001),
# M0_SCOPE.md (quick capture, Needs Review queue, optional receipt/category/
# payment source), M0_RETENTION.md (no deletion; receipt versions preserved).
# Boundary: capture and evidence only — no review confirmation, no ledger
# posting, no reimbursement integration (M5-002+). These views create zero
# journal entries.


@login_required
def expense_capture_list(request):
    """Durable expense queue: every capture, Needs Review highlighted.

    M5-006 visibility: each row also carries what has already been refunded against
    the capture's reviewed expense, whether any of that refund touches client
    billing, and whether the linked client purchase is currently blocked from being
    billed. These are the same recorded facts the billing guard enforces; showing
    them here writes nothing.
    """
    from . import report_links
    from .expense_visibility import capture_queue_rows
    from .expenses import get_expense_captures, get_needs_review_captures

    all_captures = get_expense_captures()
    needs_review = get_needs_review_captures()
    parsed_filter = report_links.parse_id_list(request, "capture_ids")
    return_url = report_links.safe_return_url(request)
    captures = all_captures
    if parsed_filter["active"]:
        wanted = set(parsed_filter["ids"])
        captures = [capture for capture in all_captures if capture.pk in wanted]
        matched_ids = [capture.pk for capture in captures]
        missing_ids = [value for value in parsed_filter["ids"]
                       if value not in set(matched_ids)]
    else:
        matched_ids = []
        missing_ids = []
    filter_state = report_links.filter_context(
        param="capture_ids", parsed=parsed_filter,
        matched_ids=matched_ids, missing_ids=missing_ids,
        return_url=return_url, total_count=len(all_captures))
    rows = capture_queue_rows(captures)
    needs_review_ids = {capture.pk for capture in needs_review}
    if parsed_filter["active"]:
        needs_review_count = sum(1 for capture in captures
                                 if capture.pk in needs_review_ids)
    else:
        needs_review_count = len(needs_review)
    return render(request, "core/expense_capture_list.html", {
        "rows": rows,
        "needs_review_count": needs_review_count,
        "total_count": len(captures),
        "all_total_count": len(all_captures),
        "filter_state": filter_state,
        "refunded_count": sum(1 for row in rows if row["refund_count"]),
        "billing_review_count": sum(
            1 for row in rows if row["billing_review_required"]),
        "billing_blocked_count": sum(1 for row in rows if row["blocked_reason"]),
    })


@login_required
def expense_capture_create(request):
    """Quick expense capture form.

    A fresh capture_token is issued per form view; a retried submit of the
    same form returns the existing capture instead of duplicating it, while
    a new visit to this page issues a new token so a separate intentional
    purchase of the same amount is allowed. A resubmit of the same token with
    changed details is refused: the saved capture is not modified and the page
    points at it.
    """
    from .expenses import (
        CaptureConflictError,
        capture_expense,
        new_capture_token,
        ExpenseServiceError,
    )

    if request.method == "POST":
        form = ExpenseCaptureForm(request.POST)
    else:
        form = ExpenseCaptureForm(initial={"capture_token": new_capture_token()})
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            capture, created = capture_expense(
                capture_token=data["capture_token"],
                capture_date=data["capture_date"],
                amount_cents=data["amount_cents"],
                vendor=data.get("vendor", ""),
                description=data.get("description", ""),
                business_purpose=data.get("business_purpose", ""),
                category=data.get("category"),
                payment_source=data.get("payment_source"),
                funding_account=data.get("funding_account"),
            )
        except CaptureConflictError as e:
            # Same form token, different details: the saved capture is left
            # exactly as it was and the owner is shown where it lives.
            messages.error(request, str(e))
            return render(request, "core/expense_capture_create.html", {
                "form": form,
                "existing_capture": e.capture,
            })
        except ExpenseServiceError as e:
            messages.error(request, str(e))
        else:
            if created:
                messages.success(
                    request,
                    "Expense captured. It stays in Needs Review until you confirm "
                    "the details — nothing has been posted to the books yet.",
                )
            else:
                messages.info(
                    request,
                    "This capture was already saved (the submit was a retry); no "
                    "duplicate was created.",
                )
            return redirect("expense_capture_detail", pk=capture.pk)
    return render(request, "core/expense_capture_create.html", {"form": form})


@login_required
def expense_capture_detail(request, pk):
    """Show one capture with its evidence state and a retryable upload form.

    An unreviewed capture linked to a client purchase also shows the domain's
    own compatibility answer (``expense_review.purchase_review_blocker``): only
    an ambiguous link stops the review, and a compatible link offers the review
    here exactly as the review service would accept it.

    A reviewed capture also shows what was recorded after the review: every
    vendor refund against the reviewed charge (with the current recorded basis and
    the capacity still unrefunded), every auditable correction, and why the linked
    client purchase can or cannot be billed. Those are the same rows the refund,
    correction and billing services enforce, read through the same read-only
    services: showing them here writes nothing. The "add to client billing" link is
    offered on that same current recorded basis, never on the superseded reviewed
    row, so a corrected expense is rechargeable exactly when the books say it is.
    """
    from .expense_visibility import capture_expense_facts
    from .models import ExpenseCapture
    from .expenses import verify_capture_receipt_hash

    capture = get_object_or_404(
        ExpenseCapture.objects.select_related(
            "category", "payment_source", "funding_account", "linked_purchase",
            "expense_review", "expense_review__posting_record",
            "expense_review__funding_account", "expense_review__expense_ledger",
        ),
        pk=pk,
    )
    receipt = capture.current_evidence
    hash_ok = None
    if receipt:
        try:
            hash_ok = verify_capture_receipt_hash(receipt)
        except Exception:
            hash_ok = False
    recovery = None
    purchase_receipt = None
    review_blocker = None
    if capture.linked_purchase is not None:
        from .expense_reimbursements import get_purchase_recovery
        from .models import ExpenseReview, ReceiptDocument
        recovery = get_purchase_recovery(capture.linked_purchase)
        purchase_receipt = ReceiptDocument.objects.filter(
            purchase=capture.linked_purchase, is_current=True
        ).first()
        if not ExpenseReview.objects.filter(capture_id=capture.pk).exists():
            from .expense_review import purchase_review_blocker
            review_blocker = purchase_review_blocker(capture)
    facts = capture_expense_facts(capture)
    return render(request, "core/expense_capture_detail.html", {
        "capture": capture,
        "receipt": receipt,
        "receipt_history": capture.receipts.all(),
        "hash_ok": hash_ok,
        "missing_items": capture.missing_review_items,
        "upload_form": ReceiptUploadForm(),
        "recovery": recovery,
        "purchase_receipt": purchase_receipt,
        "review_blocker": review_blocker,
        "refund_state": facts["refund_state"],
        "billing_review_required": facts["billing_review_required"],
        "corrections": facts["corrections"],
        "billing_blocker": facts["billing_blocker"],
        "issued_billing": facts["issued_billing"],
        "reimbursement": facts["reimbursement"],
        "current_posting": facts["current_posting"],
    })


@login_required
def expense_capture_upload_receipt(request, pk):
    """Attach (or replace) a receipt file for a capture.

    A failed upload — rejected bytes, a receipt-directory failure, or a
    storage write failure (including one that wrote partial bytes) — leaves no
    ExpenseReceiptFile row and no active link, removes the bytes that attempt
    wrote, and keeps any receipt the capture already had current. The capture
    stays intact and this form remains available for a visible retry.
    """
    from .models import ExpenseCapture
    from .expenses import upload_capture_receipt, ExpenseServiceError

    capture = get_object_or_404(ExpenseCapture, pk=pk)
    if request.method != "POST":
        return redirect("expense_capture_detail", pk=pk)
    form = ReceiptUploadForm(request.POST, request.FILES)
    if form.is_valid():
        f = form.cleaned_data["receipt_file"]
        try:
            upload_capture_receipt(capture, f.read(), f.name, f.content_type)
            messages.success(
                request,
                "Receipt attached and stored; its SHA-256 fingerprint was recorded "
                "so later downloads can be checked against it.",
            )
        except ExpenseServiceError as e:
            messages.error(request, str(e))
    else:
        for field, errs in form.errors.items():
            for e in errs:
                messages.error(request, e)
    return redirect("expense_capture_detail", pk=pk)


@login_required
def expense_receipt_download(request, pk):
    """Serve a stored capture receipt only after owner authentication."""
    from .models import ExpenseReceiptFile
    from .expenses import capture_receipt_bytes, ExpenseServiceError

    receipt = get_object_or_404(ExpenseReceiptFile, pk=pk)
    try:
        data = capture_receipt_bytes(receipt)
    except ExpenseServiceError as e:
        messages.error(request, str(e))
        return redirect("expense_capture_detail", pk=receipt.capture_id)
    return FileResponse(
        io.BytesIO(data),
        as_attachment=True,
        filename=receipt.filename,
        content_type=receipt.content_type,
    )
