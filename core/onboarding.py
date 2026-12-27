"""M13 guided setup: entry, durable resume, business details, starting path,
invoice essentials and the first client and work step.

Slice A (M13-001) covers entry, exploration and durable resume. M13-002 adds
steps 1-2 to the same registry: the invoice sender block edited through the
existing Business fields with a live customer-visible preview (DEC-ONBOARD-003)
and the three starting paths (DEC-ONBOARD-004). M13-003 adds step 3 under
DEC-ONBOARD-005: currency shown read-only, the existing Business payment term,
payment instructions and optional late-payment wording reviewed with a live
sample invoice (fictional customer and service, existing sender layout), and a
read-only numbering preview from core/finalize.py with conflict guidance
leading to the existing reviewed numbering setup. No number is reserved, no
automatic late fee exists, and no client, service, invoice or ledger record is
created. M13-004 adds steps 4-5 under DEC-ONBOARD-006: the first client,
service and reviewed rate (slice A, core/onboarding_customer.py) and the
first expected week with the read-only reminder review (slice B,
core/onboarding_week.py), which reuses the existing first-Monday form rule
and the existing work-week eligibility contract and never confirms hours.
M13-005 slice A adds step 6 under DEC-ONBOARD-007: the one optional payment
account (core/onboarding_account.py), chosen from the accounts active in
this book or added by nickname, type and business or personal ownership
with the existing account taxonomy; it collects no credentials, account
number or opening balance and posts nothing. The guide posts nothing,
changes no coverage state, consumes no invoice number and touches no issued
document. M13-005 slice C makes the end of this registry the final review
(step 7): it summarizes the saved records, offers the first backup as
operator-only instructions with a visible Skip for now (DEC-ONBOARD-008;
core/onboarding_backup.py owns that durable marker and no web action can
complete a backup), and completes the book only through an explicit finish
POST under the same revision guard (DEC-ONBOARD-009;
core/onboarding_finish.py). Step saves go through existing model
validation, write only the fields the step owns, and recheck the progress
revision and a business fingerprint inside the same atomic transaction
(ONBOARDING_ROADMAP.md
§Save and recovery rules; rule 5: edits never silently overwrite). The notice
step reads the effective Personal/Managed policy to explain it
(DEC-NET-006), and its optional address guidance reads only the operator's
own host configuration (DEC-NET-013); neither offers a control that could
change a policy, an address or a preference. Steps owned by later M13 tickets
join ``STEPS`` when their ticket lands, so the guide never shows a step it
cannot honour and never claims a completion that has not been saved.
"""
import hashlib
import json

from django import forms
from django.db import OperationalError, transaction
from django.utils import timezone

from . import onboarding_account
from . import onboarding_customer
from . import onboarding_finish
from . import onboarding_week
from .db_conflicts import is_serialization_conflict, retry_conflicts
from .models import BookSetup, BookSetupStep, Business

# The implemented step registry, in order. Each entry names its stable key
# and title; a step that collects owner input also carries its form builder,
# the POST field names it expects, an optional ``verify`` recheck run under
# the transaction's row lock, and an ``apply`` that persists the validated
# values and returns the marker's non-secret reference data. Later M13 steps
# (invoice, client, account, review) join this same dispatch.
SENDER_FIELDS = ("name", "postal_address", "phone", "contact_details")

STARTING_PATHS = (
    ("new", "I'm starting a new business"),
    ("switch", "I'm switching from another system"),
    ("billing_now", "I want to start billing now"),
)


class SetupBusinessForm(forms.ModelForm):
    """M13-002 step 1: the invoice sender block only, on the existing
    Business fields and their existing validation. No tax ID, currency
    choice or accounting behaviour is offered here; every other setting is
    preserved by writing only these fields (``update_fields`` at save)."""

    class Meta:
        model = Business
        fields = list(SENDER_FIELDS)
        labels = {"name": "Business name customers should see",
                  "postal_address": "Mailing address (optional)",
                  "phone": "Contact phone (optional)",
                  "contact_details": "Other contact details (optional)"}
        widgets = {"postal_address": forms.Textarea(attrs={"rows": 3}),
                   "contact_details": forms.Textarea(attrs={"rows": 2})}


class SetupPathForm(forms.Form):
    """M13-002 step 2: the starting path choice (DEC-ONBOARD-004). A saved
    choice only: it posts nothing and changes no coverage state."""

    starting_path = forms.ChoiceField(choices=STARTING_PATHS,
                                      widget=forms.RadioSelect)


def business_fingerprint(business):
    """Stable hash of the sender-block values this page was built from. A
    save whose fingerprint no longer matches the stored row is refused
    instead of overwriting what another page changed."""
    payload = json.dumps([getattr(business, field) for field in SENDER_FIELDS])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def business_step_form(data, business, setup):
    # ModelForm validation mutates its instance even on a rejected edit.
    # Keep the original for the retry token and the saved-value preview.
    from copy import copy
    return SetupBusinessForm(data, instance=copy(business))


def path_step_form(data, business, setup):
    initial = {}
    saved = saved_reference(setup, "starting_path")
    if saved.get("starting_path"):
        initial = {"starting_path": saved["starting_path"]}
    return SetupPathForm(data, initial=initial)


# M13-003 step 3 (DEC-ONBOARD-005): the invoice essentials the guide owns.
# Currency is deliberately absent: v1 is USD-only and the step shows it
# read-only, so the guide can never change it (M13_TICKETS.md: prefilled
# defaults do not authorize new currencies).
INVOICE_FIELDS = ("default_payment_term", "payment_to", "late_payment_wording")

# Fictional sample-invoice values (DEC-ONBOARD-005). Display-only: nothing
# here is saved, issued or posted, and no client or service record is made.
SAMPLE_CUSTOMER = "Sample Client Co"
SAMPLE_SERVICE = "IT support and maintenance"
SAMPLE_HOURS = "8.00"
SAMPLE_RATE = "85.00"
SAMPLE_AMOUNT = "680.00"


class SetupInvoiceForm(forms.ModelForm):
    """M13-003 step 3: the invoice essentials on the existing Business
    fields and their existing validation (M0_INVOICE_CONTRACT.md "Terms and
    due dates": Net 15 business default; DEC-TERM-002 optional reviewed
    late-payment wording, text presentation only). No currency choice, no
    numbering control and no fee automation is offered; every other setting
    is preserved by writing only these fields (``update_fields`` at save)."""

    class Meta:
        model = Business
        fields = list(INVOICE_FIELDS)
        labels = {"default_payment_term": "Standard payment terms",
                  "payment_to": "Payment instructions shown on invoices (optional)",
                  "late_payment_wording": "Late-payment wording (optional)"}
        widgets = {"payment_to": forms.Textarea(attrs={"rows": 3}),
                   "late_payment_wording": forms.Textarea(attrs={"rows": 2})}


def invoice_fingerprint(business):
    """Stable hash of the invoice-default values this page was built from,
    checked inside the atomic save so a stale page cannot silently
    overwrite invoice settings another page changed (rule 5)."""
    payload = json.dumps([getattr(business, field) for field in INVOICE_FIELDS])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def invoice_step_form(data, business, setup):
    # ModelForm validation mutates its instance even on a rejected edit.
    # Keep the original for the retry token and the saved-value preview.
    from copy import copy
    return SetupInvoiceForm(data, instance=copy(business))


def verify_invoice_fingerprint(business, data):
    """Re-read the row under the transaction's lock and refuse a blind
    overwrite of the invoice defaults (rule 5), with the same stale-race
    handling as the sender-block check."""
    current = Business.objects.select_for_update().filter(pk=business.pk).first()
    if current is None:
        raise SetupRefused(404, "This book no longer exists. Nothing was saved.")
    if data.get("invoice_fingerprint") != invoice_fingerprint(current):
        raise SetupRefused(
            409, "The invoice settings changed since this page was opened. "
                 "Books did not overwrite them. The current settings are shown.")
    return current


def apply_invoice_step(business, form):
    for field in INVOICE_FIELDS:
        setattr(business, field, form.cleaned_data[field])
    business.save(update_fields=list(INVOICE_FIELDS) + ["updated_at"])
    return {"fingerprint": invoice_fingerprint(business)}


def invoice_numbering_preview():
    """Read-only numbering preview for step 3 (DEC-ONBOARD-005).

    ``core/finalize.py get_next_number_preview`` reports the next available
    number for the current year without reserving it, and this helper adds
    why it starts where it does so numbering conflicts are visible: numbers
    already present on invoices or archived legacy records, and a counter
    ahead of those records (for example a failed reservation, never reused).
    Nothing here writes, reserves a number or changes a past invoice; the
    review path is the existing reviewed numbering setup.
    """
    from django.utils import timezone
    from .finalize import get_next_number_preview
    from .legacy import known_number_floor
    from .models import InvoiceNumberSequence

    year = timezone.localdate().year
    known_floor = known_number_floor(year)
    sequence = InvoiceNumberSequence.objects.filter(year=year).first()
    counter_last = sequence.last_number if sequence is not None else 0
    return {"year": year,
            "next": get_next_number_preview(year),
            "known_floor": known_floor,
            "known_floor_number": f"{year}-{known_floor:03d}" if known_floor else "",
            "counter_last": counter_last,
            "counter_ahead": counter_last > known_floor}


def invoice_sample():
    """The fictional sample-invoice values for the live preview. Building
    the sample reads nothing and saves nothing."""
    return {"customer": SAMPLE_CUSTOMER, "service": SAMPLE_SERVICE,
            "hours": SAMPLE_HOURS, "rate": SAMPLE_RATE, "amount": SAMPLE_AMOUNT}


def verify_business_fingerprint(business, data):
    """Re-read the row under the transaction's lock and refuse a blind
    overwrite (rule 5). SQLite cannot lock rows, so a racing commit makes
    this transaction stale and ``retry_conflicts`` re-runs the check
    against the fresh snapshot."""
    current = Business.objects.select_for_update().filter(pk=business.pk).first()
    if current is None:
        raise SetupRefused(404, "This book no longer exists. Nothing was saved.")
    if data.get("business_fingerprint") != business_fingerprint(current):
        raise SetupRefused(
            409, "The business details changed since this page was opened. "
                 "Books did not overwrite them. The current details are shown.")
    return current


def apply_business_step(business, form):
    for field in SENDER_FIELDS:
        setattr(business, field, form.cleaned_data[field])
    business.save(update_fields=list(SENDER_FIELDS) + ["updated_at"])
    return {"fingerprint": business_fingerprint(business)}


def apply_path_step(business, form):
    return {"starting_path": form.cleaned_data["starting_path"]}


STEPS = (
    {"key": "network_notice", "title": "Your Books address and who controls it"},
    {"key": "business_details", "title": "Tell us about your business",
     "fields": SENDER_FIELDS + ("business_fingerprint",),
     "form": business_step_form, "verify": verify_business_fingerprint,
     "apply": apply_business_step},
    {"key": "starting_path", "title": "Where are you starting?",
     "fields": ("starting_path",),
     "form": path_step_form, "apply": apply_path_step},
    {"key": "invoice_essentials", "title": "Set up invoices",
     "fields": INVOICE_FIELDS + ("invoice_fingerprint",),
     "form": invoice_step_form, "verify": verify_invoice_fingerprint,
     "apply": apply_invoice_step},
    # M13-004 slice A (DEC-ONBOARD-006): choose or add client and service,
    # review the hourly rate and effective date, engagement handled
    # internally, visible Skip for now.
    {"key": onboarding_customer.STEP_KEY, "title": "Who do you work for?",
     "fields": onboarding_customer.CUSTOMER_FIELDS,
     "form": onboarding_customer.customer_step_form,
     "apply": onboarding_customer.apply_customer_step, "skip": True},
    # M13-004 slice B (DEC-ONBOARD-006, ONBOARDING_ROADMAP.md step 5): the
    # first expected week and the reminder review. The Monday is reviewed
    # with the existing EngagementFirstWeekForm rule, the reviewable first
    # week comes from the existing eligibility contract, and the configured
    # reminders are shown read-only. Skippable: a skipped step, or a step
    # whose client step was skipped, creates no week row.
    {"key": onboarding_week.STEP_KEY, "title": "How do you record work?",
     "fields": onboarding_week.WEEK_FIELDS,
     "form": onboarding_week.week_step_form,
     "apply": onboarding_week.apply_week_step, "skip": True},
    # M13-005 slice A (DEC-ONBOARD-007, ONBOARDING_ROADMAP.md step 6): the
    # one optional payment account. Choose one existing active account or
    # add one by nickname, type and business or personal ownership using
    # the existing account taxonomy and validation; visible Skip for now.
    # No credentials, account number, institution, last-4 or opening
    # balance is collected, and nothing is posted or zeroed.
    {"key": onboarding_account.STEP_KEY,
     "title": "Where do customers usually send payments?",
     "fields": onboarding_account.ACCOUNT_FIELDS,
     "form": onboarding_account.account_step_form,
     "apply": onboarding_account.apply_account_step, "skip": True},
    # M13-005 slice C: the end of this registry is the final review (step 7,
    # ONBOARDING_ROADMAP.md "Review and start"). It is a state, not a form
    # step: the wizard shows the saved summary, the first backup offer and
    # Finish there; completion is an explicit finish action under the same
    # revision guard, so the guide never shows a step it cannot honour.
)

ACTIONS = ("start", "explore", "continue", "back", "exit", "skip",
           "skip_backup", "finish")


class SetupRefused(Exception):
    """A guide submission this book cannot accept right now. ``status`` is
    the HTTP status the view answers with; nothing is written."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class SetupStale(SetupRefused):
    """The submitted progress revision no longer matches the stored one:
    another tab, a double click or an old page already acted."""

    def __init__(self):
        super().__init__(
            409, "This page is out of date. Books did not write anything "
                 "again. The current setup progress is shown.")


class SetupInvalid(SetupRefused):
    """A step form failed its existing validation. Nothing was saved; the
    wizard re-renders with the field errors and the same revision."""

    def __init__(self, form):
        super().__init__(422, "Please fix the highlighted fields. Nothing was saved.")
        self.form = form


def book():
    """The single book this installation serves (v1 one-owner, one-book)."""
    from .models import Business
    return Business.objects.first()


def step_keys():
    return tuple(step["key"] for step in STEPS)


def position(setup):
    """Index into STEPS where the owner stands.

    ``current_step`` names the resumed step when it is set. Otherwise the
    guide resumes at the first implemented step with no saved marker, and
    reports the end of this update (index == len(STEPS)) when every
    implemented step is saved.
    """
    keys = step_keys()
    if setup.current_step:
        return keys.index(setup.current_step) if setup.current_step in keys else 0
    saved = set(BookSetupStep.objects.filter(setup=setup)
                .values_list("key", flat=True))
    for index, key in enumerate(keys):
        if key not in saved:
            return index
    return len(keys)


def saved_keys(setup):
    return {step.key: step for step in BookSetupStep.objects.filter(setup=setup)}


def saved_reference(setup, key):
    """The durable validated reference data saved for one step, rechecked on
    resume. Empty when the step has no saved marker or its data is not the
    validated mapping the step writes."""
    marker = BookSetupStep.objects.filter(setup=setup, key=key).first()
    if marker is None or not isinstance(marker.data, dict):
        return {}
    return marker.data


def _mark_saved(setup, key, reference, status=BookSetupStep.STATUS_SAVED):
    """One marker per book and step: a revisit updates the existing marker's
    data instead of recording the step twice."""
    marker = BookSetupStep.objects.filter(setup=setup, key=key).first()
    if marker is None:
        BookSetupStep.objects.create(setup=setup, key=key,
                                     status=status, data=reference)
    else:
        marker.status = status
        marker.data = reference
        marker.save()


def _mark_skipped(setup, key):
    """An explicit Skip for now records the decision only: no client,
    service, engagement, rate or week is created by a skipped step."""
    _mark_saved(setup, key, {"skipped": True}, status=BookSetupStep.STATUS_SKIPPED)


def checklist(setup):
    """Overview resume checklist rows for the implemented steps."""
    saved = saved_keys(setup)
    rows = []
    for index, step in enumerate(STEPS):
        marker = saved.get(step["key"])
        if marker is not None and marker.status == BookSetupStep.STATUS_SKIPPED:
            state = "skipped"
        elif marker is not None:
            state = "saved"
        else:
            state = "next" if index == position(setup) else "later"
        rows.append({"key": step["key"], "title": step["title"], "state": state})
    return rows


def apply_action(business, action, revision, data=None):
    # SQLite does not lock rows for SELECT FOR UPDATE. Re-read the revision,
    # the business fingerprint and every recheck in a fresh transaction after
    # a writer wins a race on the same snapshot.
    try:
        return retry_conflicts(lambda: _apply_action(business, action, revision, data))
    except OperationalError as exc:
        if not is_serialization_conflict(exc):
            raise
        raise SetupRefused(409, "Books is busy. Check your progress and try again.") from exc


def _step_submitted(step, data):
    return (data is not None and step.get("form") is not None
            and any(field in data for field in step["fields"]))


def _save_step_form(step, business, setup, data):
    """Validate a submitted step form with its existing validation, recheck
    under the transaction's lock, persist only what the step owns and return
    the marker reference data. Raises SetupInvalid with no write."""
    # A missing text control is different from deliberately clearing it.
    # Never replace a saved sender or payment instruction on a partial POST.
    if step["key"] in ("business_details", "invoice_essentials",
                       onboarding_customer.STEP_KEY, onboarding_week.STEP_KEY,
                       onboarding_account.STEP_KEY):
        if any(field not in data for field in step["fields"]):
            raise SetupRefused(400, "Some details did not arrive. Nothing was saved. Please try again.")
    form = step["form"](data, business, setup)
    if not form.is_valid():
        raise SetupInvalid(form)
    locked = step["verify"](business, data) if step.get("verify") else business
    return step["apply"](locked, form)


@transaction.atomic
def _apply_action(business, action, revision, data):
    """Apply one guide action to this book's progress and return a result
    dict {"level", "message", "next"}.

    Every submission is checked against the stored progress revision under a
    row lock, so a stale tab or a repeated click cannot advance the guide
    twice or duplicate a step marker (PERMISSIONS.md submission rule;
    M13_TICKETS.md 001 acceptance). ``level`` maps to the messages framework,
    ``next`` to the url name the view redirects to.
    """
    if action not in ACTIONS:
        raise SetupRefused(400, "Unknown request. Nothing was saved.")
    if not isinstance(revision, int) or revision < 0:
        raise SetupRefused(400, "This form is missing its progress check. "
                                "Nothing was saved.")

    setup = BookSetup.objects.select_for_update().filter(business=business).first()
    if setup is None:
        if action != "start":
            raise SetupRefused(404, "No guided setup has been started for this book.")
        if revision != 0:
            raise SetupStale
        setup, created = BookSetup.objects.get_or_create(business=business)
        if not created:
            raise SetupStale
    elif revision != setup.revision:
        raise SetupStale

    if action in ("finish", "skip_backup") and setup.stage == BookSetup.STAGE_COMPLETED:
        # A completed book re-posting an old review page answers with the
        # completion: no second completion, no second celebration.
        return {"level": "info",
                "message": "Setup for this book is already complete.",
                "next": "home"}

    if action == "start":
        if setup.stage == BookSetup.STAGE_COMPLETED:
            return {"level": "info",
                    "message": "Setup for this book is already complete.",
                    "next": "home"}
        if setup.stage != BookSetup.STAGE_INVITED:
            return {"level": "info",
                    "message": "Guided setup is already available from Overview.",
                    "next": "book_setup"}
        setup.stage = BookSetup.STAGE_IN_PROGRESS
        setup.current_step = ""
        setup.first_choice_at = timezone.now()
        setup.revision += 1
        setup.save()
        return {"level": "success", "message": "Guided setup started.",
                "next": "book_setup"}

    if action == "explore":
        if setup.stage == BookSetup.STAGE_COMPLETED:
            return {"level": "info",
                    "message": "Setup for this book is already complete.",
                    "next": "home"}
        if setup.stage != BookSetup.STAGE_INVITED:
            return {"level": "info",
                    "message": "Your setup checklist stays on Overview.",
                    "next": "home"}
        setup.stage = BookSetup.STAGE_EXPLORING
        setup.first_choice_at = timezone.now()
        setup.revision += 1
        setup.save()
        return {"level": "info",
                "message": "Explore away. Your setup checklist stays on "
                           "Overview and nothing is lost.",
                "next": "home"}

    if setup.stage not in (BookSetup.STAGE_EXPLORING, BookSetup.STAGE_IN_PROGRESS):
        raise SetupRefused(
            400, "Choose Set up your books or Explore Books first on Overview "
                 "before using the guide.")

    index = position(setup)

    if action in ("finish", "skip_backup") and index < len(STEPS):
        raise SetupRefused(
            400, "The review, the first backup offer and Finish become "
                 "available once every step here is saved or skipped. Your "
                 "saved progress is kept.")

    if action == "exit":
        step = STEPS[index] if index < len(STEPS) else None
        if step is not None and _step_submitted(step, data):
            # "Save and exit" on a collecting step: valid edits are saved
            # through the step's existing validation, the step is marked, and
            # the owner's position stays here for resume.
            reference = _save_step_form(step, business, setup, data)
            _mark_saved(setup, step["key"], reference)
            onboarding_week.invalidate_stale_dependents(setup, step["key"], reference)
            setup.stage = BookSetup.STAGE_IN_PROGRESS
            setup.revision += 1
            setup.save()
            return {"level": "success",
                    "message": "Edits saved. Your progress is kept; resume from "
                               "Overview any time.",
                    "next": "home"}
        # Progress is already durable; a plain exit writes nothing and is
        # repeatable.
        return {"level": "info",
                "message": "Setup progress saved. Resume from Overview any time.",
                "next": "home"}

    if action == "back":
        if index == 0:
            raise SetupRefused(
                400, "This is the first step. Use Save and "
                     "exit to return to Overview.")
        setup.current_step = step_keys()[index - 1]
        setup.stage = BookSetup.STAGE_IN_PROGRESS
        setup.revision += 1
        setup.save()
        return {"level": "info", "message": "Back to a saved step.",
                "next": "book_setup"}

    if action == "skip":
        # A visible Skip for now on a step the ticket allows to skip: it
        # records the decision only and creates nothing else (M13_TICKETS.md
        # 004: "Skip or resume without duplicates").
        if index >= len(STEPS):
            raise SetupRefused(
                400, "Nothing is left to skip right now. Your saved progress is kept.")
        step = STEPS[index]
        if not step.get("skip"):
            raise SetupRefused(
                400, "This step cannot be skipped. Save it, or use Save and exit.")
        marker = BookSetupStep.objects.filter(setup=setup, key=step["key"]).first()
        if marker is not None and marker.status == BookSetupStep.STATUS_SAVED:
            raise SetupRefused(
                400, "This step is already saved. Use Back to change it, "
                     "or Continue to move on.")
        _mark_skipped(setup, step["key"])
        setup.stage = BookSetup.STAGE_IN_PROGRESS
        setup.current_step = step_keys()[index + 1] if index + 1 < len(STEPS) else ""
        setup.revision += 1
        setup.save()
        return {"level": "info",
                "message": "Skipped for now. Nothing was created. You can add "
                           "this later, or use Back to change your choice.",
                "next": "book_setup"}

    if action == "skip_backup":
        # DEC-ONBOARD-008's Skip for now on the final review: it records the
        # guide's side of the one first_backup row (the same row the local
        # server.py first-backup command later turns into saved evidence)
        # and creates nothing else. A recorded marker is never rewritten
        # (rule 5), and only the local command can record a backup:
        # PERMISSIONS.md gives backup to the operator's local procedure
        # alone, so no web action here can complete one.
        marker = BookSetupStep.objects.filter(
            setup=setup, key=onboarding_finish.BACKUP_KEY).first()
        if marker is not None and marker.status == BookSetupStep.STATUS_SAVED:
            raise SetupRefused(
                400, "A first Books backup is already recorded for this "
                     "book. Nothing was changed.")
        if marker is not None:
            # A fresh repeat over the same decision: durable already, no
            # second write and no second revision bump.
            return {"level": "info",
                    "message": "You already chose to skip the first backup. "
                               "The Overview keeps the reminder until your "
                               "operator records one.",
                    "next": "book_setup"}
        _mark_skipped(setup, onboarding_finish.BACKUP_KEY)
        setup.revision += 1
        setup.save()
        return {"level": "info",
                "message": "First backup skipped for now. Nothing was "
                           "created. The Overview keeps a backup reminder "
                           "until your operator records a first Books "
                           "backup.",
                "next": "book_setup"}

    if action == "finish":
        # The explicit completion (DEC-ONBOARD-009): every required step
        # saved, every optional step saved or skipped, checked inside this
        # same transaction under the locked revision row.
        return onboarding_finish.apply_finish(business, setup, STEPS)

    # continue
    if index >= len(STEPS):
        raise SetupRefused(
            400, "Nothing is left to continue right now. Your saved progress is kept.")
    step = STEPS[index]
    reference = {}
    if step.get("form") is not None:
        if not _step_submitted(step, data):
            raise SetupRefused(400, "This step's details did not arrive. "
                                    "Nothing was saved.")
        reference = _save_step_form(step, business, setup, data)
    _mark_saved(setup, step["key"], reference)
    onboarding_week.invalidate_stale_dependents(setup, step["key"], reference)
    setup.stage = BookSetup.STAGE_IN_PROGRESS
    setup.current_step = step_keys()[index + 1] if index + 1 < len(STEPS) else ""
    setup.revision += 1
    setup.save()
    return {"level": "success",
            "message": "Step saved.",
            "next": "book_setup"}


def administration_notice(request):
    """Read the effective network administration policy to explain it
    (DEC-NET-006). Read-only: it never selects, edits or stores a policy,
    and a failed lookup must not lock the guide or claim a policy it cannot
    see. The live read is what carries an operator override made after the
    installer was prepared.
    """
    from django.conf import settings

    mode = getattr(settings, "BOOKS_SERVE_MODE", "")
    if mode != "builtin":
        return {"state": "operator-managed"}
    if not request.is_secure():
        return {"state": "unavailable"}
    from .network_client import exchange
    try:
        status = exchange({"action": "status",
                           "peer": request.META.get("REMOTE_ADDR", ""),
                           "local": request.META.get("SERVER_NAME", "")})
    except (OSError, ValueError):
        return {"state": "unavailable"}
    policy = status.get("policy")
    if policy not in ("personal", "managed"):
        return {"state": "unavailable"}
    return {"state": "known", "policy": policy, "web": bool(status.get("web"))}


def address_choice(request):
    """Read-only address guidance for the notice step (DEC-NET-013).

    It publishes what the native connection help already trusts
    (config/native_settings.py ``connection_help``): the operator-configured
    name and approved address records from the host allowlist, plus whether
    this browser reached Books by that name over HTTPS. Guidance appears
    only on the built-in HTTPS page. Nothing here talks to the network
    backend, writes, redirects, prefers a name over the working IP address,
    or offers a control that could change an address, a certificate or a
    preference; the IP default stays whatever the owner paired with.
    """
    from django.conf import settings

    if getattr(settings, "BOOKS_SERVE_MODE", "") != "builtin" or not request.is_secure():
        return None
    from ipaddress import ip_address
    records = []
    host = None
    for item in settings.ALLOWED_HOSTS:
        try:
            address = ip_address(item.strip("[]"))
        except ValueError:
            host = item
        else:
            records.append(("A" if address.version == 4 else "AAAA", str(address)))
    using_name = host is not None and request.get_host().lower().split(":")[0] == host
    return {"name": host, "records": records, "using_name": using_name,
            "discovery": bool(host and host.lower().endswith(".local"))}
