"""M13-001 browser entry for guided setup: invitation, resume and exit.

Every write here is a progress mark applied through
``core.onboarding.apply_action`` under the stored progress revision. Sign-in,
throttling, pairing closure and every bookkeeping route are untouched
(ONBOARDING_ROADMAP.md §Where the guide starts; DEC-ONBOARD-002). A stale or
repeated submission is refused with 409 and re-shows the current progress,
so nothing is written twice (PERMISSIONS.md submission rule).
"""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import onboarding
from . import onboarding_account
from . import onboarding_customer
from . import onboarding_finish
from . import onboarding_week
from .models import BookSetup


def _wizard(request, business, *, notice_text=None, status=200, step_form=None):
    """Render the guide at the book's current durable position."""
    setup = BookSetup.objects.filter(business=business).first()
    context = {
        "offer": setup is None,
        "invited": setup is not None and setup.stage == BookSetup.STAGE_INVITED,
        "completed": setup is not None and setup.stage == BookSetup.STAGE_COMPLETED,
        "notice_text": notice_text,
        "revision": setup.revision if setup is not None else 0,
    }
    if setup is not None and not context["invited"] and not context["completed"]:
        index = onboarding.position(setup)
        context["step_number"] = index + 1
        context["offer"] = False
        context["checklist"] = onboarding.checklist(setup)
        context["step"] = onboarding.STEPS[index] if index < len(onboarding.STEPS) else None
        context["all_saved"] = index >= len(onboarding.STEPS)
        context["all_saved_text"] = (
            "Every step available so far is saved or skipped."
            if any(row["state"] == "skipped" for row in context["checklist"])
            else "Every step available so far is saved.")
        context["show_continue"] = index < len(onboarding.STEPS)
        context["show_back"] = index > 0
        if context["all_saved"]:
            # M13-005 slice C: the final review at the end of STEPS — a
            # read-only summary of the saved records, the durable
            # first-backup state and the links for skipped tasks.
            # Building it writes nothing.
            context["review"] = onboarding_finish.review_context(business, setup)
        if context["step"] and context["step"]["key"] == "network_notice":
            context["network_notice"] = onboarding.administration_notice(request)
            # Read-only DEC-NET-013 guidance from the operator's host
            # configuration; it supplies no control and writes nothing.
            context["address"] = onboarding.address_choice(request)
        if context["step"] and context["step"].get("form") is not None:
            # A collecting step: prefilled from the saved record (or rebound
            # with the owner's own input and its errors after a refusal).
            # Building the form reads only; it saves nothing.
            from django.conf import settings
            context["business"] = business
            context["timezone_name"] = settings.TIME_ZONE
            context["step_form"] = (
                step_form if step_form is not None
                else context["step"]["form"](None, business, setup))
            if context["step"]["key"] == "business_details":
                context["business_fingerprint"] = onboarding.business_fingerprint(business)
            if context["step"]["key"] == "invoice_essentials":
                # Read-only context for step 3: the invoice-default retry
                # token, the numbering preview (no reservation) and the
                # fictional sample values. Building them writes nothing.
                context["invoice_fingerprint"] = onboarding.invoice_fingerprint(business)
                context["numbering"] = onboarding.invoice_numbering_preview()
                context["sample"] = onboarding.invoice_sample()
            if context["step"]["key"] == onboarding_customer.STEP_KEY:
                # Read-only context for step 4: the saved references, the
                # current rates already in this book (review before choosing,
                # with links to the existing engagement review) and whether
                # this step was skipped. Building it writes nothing.
                context["customer"] = onboarding_customer.wizard_context(business, setup)
            if context["step"]["key"] == onboarding_week.STEP_KEY:
                # Read-only context for step 5: the revalidated saved
                # engagement/client/service/current-rate references, the
                # first-week state under the existing eligibility rules and
                # the saved reminder schedule with the next upcoming prompt.
                # Building it writes nothing.
                context["week"] = onboarding_week.wizard_context(business, setup)
            if context["step"]["key"] == onboarding_account.STEP_KEY:
                # Read-only context for step 6: the revalidated saved
                # account, the accounts already active in this book (review
                # before choosing, with a link to the existing Accounts
                # pages) and whether this step was skipped. Building it
                # writes nothing.
                context["account"] = onboarding_account.wizard_context(business, setup)
    return render(request, "core/book_setup.html", context, status=status)


@never_cache
@require_http_methods(["GET", "POST"])
@login_required
def book_setup(request):
    """The guided book setup wizard for this installation's single book.

    A fresh paired book is invited; an existing book with no progress row is
    offered the guide on demand and is never invited, reset or rewritten.
    """
    business = onboarding.book()
    if business is None:
        return render(request, "core/book_setup.html",
                      {"no_book": True,
                       "notice_text": "This installation has no book yet. Nothing was saved."},
                      status=200 if request.method == "GET" else 400)

    if request.method == "POST":
        raw = request.POST.get("revision", "")
        revision = int(raw) if len(raw) <= 19 and raw.isascii() and raw.isdecimal() else -1
        try:
            result = onboarding.apply_action(
                business, request.POST.get("action", ""), revision, request.POST)
        except onboarding.SetupInvalid as invalid:
            # Existing validation refused the edits: the wizard re-renders
            # with the field errors and nothing was written.
            return _wizard(request, business, notice_text=invalid.message,
                           status=invalid.status, step_form=invalid.form)
        except onboarding.SetupRefused as refused:
            if refused.status == 409:
                return _wizard(request, business, notice_text=refused.message, status=409)
            if refused.status == 404:
                messages.error(request, refused.message)
                return redirect("home")
            messages.error(request, refused.message)
            return redirect("book_setup")
        if result.get("finished"):
            # Consume the celebration once on the redirected GET. Refresh
            # must not repeat a write or ask the owner to resubmit.
            request.session["setup_finished"] = business.pk
            return redirect("book_setup")
        level = messages.SUCCESS if result["level"] == "success" else messages.INFO
        messages.add_message(request, level, result["message"])
        return redirect(result["next"])

    if request.session.pop("setup_finished", None) == business.pk:
        setup = BookSetup.objects.filter(business=business, stage=BookSetup.STAGE_COMPLETED).first()
        if setup is not None:
            return render(request, "core/book_setup_finish.html", {
                "business": business,
                "review": onboarding_finish.review_context(business, setup),
                "sparks": onboarding_finish.fireworks_sparks(),
            })
    return _wizard(request, business)
