"""M13-004 slice A: the first client and work step (DEC-ONBOARD-006).

Step 4 of the guide (ONBOARDING_ROADMAP.md "Who do you work for?"): choose
or add a client and a service, review the hourly rate and its effective
date, with advanced options collapsed and a visible **Skip for now**. The
engagement is handled behind the scenes — the owner never sees a separate
engagement screen — using the same record shapes and reviewed rules as the
existing Client/Service/Engagement/EffectiveRate forms (core/forms.py
ClientForm / EngagementForm / EffectiveRateForm):

- existing services/forms reuse: the same "choose existing or add a new
  one, not both" rule, the same case-insensitive duplicate prompts, and
  dollars-in / integer-cents-out money (never binary floating point);
- no arbitrary first match: the owner must name the client and the service,
  and a client+service pair with more than one active engagement is refused
  with guidance to the existing engagement review instead of a guess;
- rate policy (M0_INVOICE_CONTRACT.md "Rates and weekly work";
  EffectiveRate is append-only): a matching current rate is reused, a new
  date appends a new rate version, and a same-date different amount is a
  conflict that is refused with guidance to the engagement's existing
  Correct rate review — Books never silently replaces or rewrites a saved
  rate (rule 5);
- retries cannot duplicate: the guide's progress revision rejects a stale or
  double submission before anything is written, and a revisit over the same
  client/service pair reuses the existing engagement and matching rate;
- the whole step writes all-or-nothing inside the wizard's atomic
  transaction, and the step marker stores only stable non-secret record
  references, which are rechecked (active client/service, current rate) on
  revisit.

The first workweek and reminders are the following slice; nothing here
creates a WorkWeek, confirms hours, posts or touches an issued document.
"""
from decimal import Decimal

from django import forms
from django.db import IntegrityError
from django.urls import reverse

from .models import BookSetupStep, Client, EffectiveRate, Engagement, Service

STEP_KEY = "first_client"

# POST fields this step owns (checked by the wizard's arrival guard).
CUSTOMER_FIELDS = ("client_choice", "new_client_name", "service_choice",
                   "new_service_name", "hourly_rate", "effective_from",
                   "weekend_rate")


class SetupCustomerForm(forms.Form):
    """The step's form: existing records first, new records only by explicit
    request. Field rules mirror the reviewed ClientForm/EngagementForm/
    EffectiveRateForm choices and validation without editing those forms."""

    client_choice = forms.ModelChoiceField(
        queryset=Client.objects.all(),
        required=False, label="Who do you work for?",
        empty_label="Choose an existing client")
    new_client_name = forms.CharField(
        max_length=200, required=False, label="Or add a new client",
        help_text="Only if the client is not in the list. Existing clients are never duplicated.")
    service_choice = forms.ModelChoiceField(
        queryset=Service.objects.all(),
        required=False, label="What kind of work?",
        empty_label="Choose a service from the menu")
    new_service_name = forms.CharField(
        max_length=300, required=False, label="Or add a new service",
        help_text="Creates a reusable option for this and future engagements.")
    hourly_rate = forms.DecimalField(
        label="Hourly rate (USD)", min_value=Decimal("0.01"),
        max_digits=12, decimal_places=2,
        widget=forms.NumberInput(attrs={"placeholder": "100.00", "step": "0.01"}),
        help_text="Exact amount, to the cent. Books saves it as a rate version with its effective date.")
    effective_from = forms.DateField(
        label="Rate effective from",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        help_text="Which week the rate starts billing. Earlier rates and history stay as they are.")
    weekend_rate = forms.DecimalField(
        label="Weekend hourly rate (USD, optional)", min_value=Decimal("0.01"),
        max_digits=12, decimal_places=2, required=False,
        widget=forms.NumberInput(attrs={"step": "0.01"}),
        help_text="Saturday and Sunday only. Leave blank to bill weekend days at the regular rate.")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["client_choice"].widget.attrs["aria-label"] = "Choose an existing client"
        self.fields["service_choice"].widget.attrs["aria-label"] = "Choose an existing service"
        # Fresh per instantiation, like EngagementForm: the menus show the
        # records that are active right now — never a cached list — and a
        # deactivated record fails the choice check instead of being reused.
        self.fields["client_choice"].queryset = (
            Client.objects.filter(is_active=True).order_by("name"))
        self.fields["service_choice"].queryset = (
            Service.objects.filter(is_active=True).order_by("name"))

    def clean(self):
        cleaned = super().clean()
        client = cleaned.get("client_choice")
        new_client = (cleaned.get("new_client_name") or "").strip()
        if client is not None and new_client:
            raise forms.ValidationError(
                "Choose an existing client or add a new one, not both.")
        if client is None and not new_client:
            self.add_error("client_choice", "Choose a client or add a new one.")
        if new_client and Client.objects.filter(name__iexact=new_client).exists():
            self.add_error("new_client_name",
                           "This client already exists. Choose it from the menu.")
        cleaned["new_client_name"] = new_client

        # Same reviewed rule as EngagementForm: choose or add, never both,
        # and a case-insensitive name match points back at the menu.
        service = cleaned.get("service_choice")
        new_service = (cleaned.get("new_service_name") or "").strip()
        if service is not None and new_service:
            raise forms.ValidationError(
                "Choose an existing service or add a new one, not both.")
        if service is None and not new_service:
            self.add_error("service_choice", "Choose a service or add a new one.")
        if new_service and Service.objects.filter(name__iexact=new_service).exists():
            self.add_error("new_service_name",
                           "This service already exists. Select it from the menu.")
        cleaned["new_service_name"] = new_service
        return cleaned


def _money(cents):
    return f"${cents // 100}.{cents % 100:02d}"


def saved_customer_reference(setup):
    """The step's saved marker data, or {} when the step is unsaved, skipped
    or its data is not the validated mapping this step writes."""
    marker = BookSetupStep.objects.filter(setup=setup, key=STEP_KEY).first()
    if (marker is None or marker.status != BookSetupStep.STATUS_SAVED
            or not isinstance(marker.data, dict)):
        return {}
    return marker.data


def customer_step_form(data, business, setup):
    """Prefill from the saved marker, rechecking each reference: a client or
    service that is no longer active, or a rate that is no longer current,
    simply drops out of the prefill instead of being silently reused."""
    initial = {}
    reference = saved_customer_reference(setup)
    if reference:
        client = Client.objects.filter(pk=reference.get("client_id"),
                                       is_active=True).first()
        service = Service.objects.filter(pk=reference.get("service_id"),
                                         is_active=True).first()
        if client is not None:
            initial["client_choice"] = client
        if service is not None:
            initial["service_choice"] = service
        rate = EffectiveRate.objects.filter(pk=reference.get("rate_id"),
                                            is_current=True).first()
        if rate is not None:
            initial["hourly_rate"] = (Decimal(rate.hourly_cents)
                                      / Decimal(100)).quantize(Decimal("0.01"))
            initial["effective_from"] = rate.effective_from
            if rate.weekend_hourly_cents is not None:
                initial["weekend_rate"] = (Decimal(rate.weekend_hourly_cents)
                                           / Decimal(100)).quantize(Decimal("0.01"))
    return SetupCustomerForm(data, initial=initial)


def apply_customer_step(business, form):
    """Resolve the chosen records, apply the reviewed rate policy and return
    the marker's stable references. Runs inside the wizard's atomic
    transaction: any refusal here writes nothing at all."""
    from .onboarding import SetupRefused

    cleaned = form.cleaned_data
    cents = int((cleaned["hourly_rate"] * 100).to_integral_value())
    weekend = cleaned.get("weekend_rate")
    weekend_cents = (int((weekend * 100).to_integral_value())
                     if weekend is not None else None)

    client = cleaned.get("client_choice")
    if client is None:
        client = Client.objects.create(name=cleaned["new_client_name"])
    service = cleaned.get("service_choice")
    if service is None:
        try:
            service = Service.objects.create(name=cleaned["new_service_name"])
        except IntegrityError:
            raise SetupRefused(
                409, "That service was added by another page in the meantime. "
                     "Nothing was saved. Choose it from the menu and try again.") from None

    # The engagement is handled behind the scenes. Reuse exactly this
    # client+service pair; never guess between several (no arbitrary first
    # match) — ambiguity goes to the existing engagement review.
    matches = list(Engagement.objects.filter(
        client=client, service=service, is_active=True).order_by("id")[:2])
    if len(matches) > 1:
        raise SetupRefused(
            409, f"{client.name} already has more than one active engagement "
                 f"for {service.name}. Books did not guess which one. Review "
                 "the engagements, then return here.")
    engagement = matches[0] if matches else Engagement.objects.create(
        client=client, service=service, description=service.name)

    # Reviewed rate policy (append-only EffectiveRate): matching current
    # rate reused; new date appends a version; same date different amount is
    # a conflict for the existing Correct rate review — never an overwrite.
    effective_from = cleaned["effective_from"]
    same_date = EffectiveRate.objects.filter(
        engagement=engagement, effective_from=effective_from,
        is_current=True).first()
    if same_date is not None:
        if (same_date.hourly_cents == cents
                and same_date.weekend_hourly_cents == weekend_cents):
            rate = same_date  # revisit/retry reuse: no second rate version
        else:
            raise SetupRefused(
                409, f"This engagement already has a rate of "
                     f"{_money(same_date.hourly_cents)} an hour effective "
                     f"{effective_from}. Books did not replace or rewrite it. "
                     "To change a saved rate, open the engagement and use "
                     "Correct rate, which keeps the old rate in history.")
    else:
        rate = EffectiveRate.objects.create(
            engagement=engagement, effective_from=effective_from,
            hourly_cents=cents, weekend_hourly_cents=weekend_cents)

    return {"client_id": client.pk, "client_name": client.name,
            "service_id": service.pk, "service_name": service.name,
            "engagement_id": engagement.pk, "rate_id": rate.pk,
            "hourly_cents": rate.hourly_cents,
            "effective_from": effective_from.isoformat(),
            "weekend_hourly_cents": rate.weekend_hourly_cents}


def wizard_context(business, setup):
    """Read-only context for the step page: the saved references (for the
    revisit note), the current rates already in this book (so the owner
    reviews before choosing, with links to the existing engagement review),
    and whether this step was skipped. Builds nothing and writes nothing."""
    rate_rows = []
    engagements = Engagement.objects.filter(is_active=True).select_related(
        "client", "service").order_by("client__name", "description")
    for engagement in engagements:
        current = engagement.rates.filter(is_current=True).order_by("effective_from")
        if not current:
            continue
        rate_rows.append({
            "client_name": engagement.client.name,
            "service_name": engagement.service.name if engagement.service else engagement.description,
            "review_url": reverse("engagement_detail", kwargs={"pk": engagement.pk}),
            "rates": [{"label": _money(rate.hourly_cents),
                       "weekend_label": (_money(rate.weekend_hourly_cents)
                                         if rate.weekend_hourly_cents is not None else None),
                       "effective_from": rate.effective_from}
                      for rate in current],
        })
    marker = BookSetupStep.objects.filter(setup=setup, key=STEP_KEY).first()
    return {"rate_rows": rate_rows,
            "skipped": marker is not None and marker.status == BookSetupStep.STATUS_SKIPPED,
            "saved": saved_customer_reference(setup)}
