"""M13-005 slice A: the one optional payment account (step 6, DEC-ONBOARD-007).

Controlling documents: ONBOARDING_ROADMAP.md step 6 and §Save and recovery
rules, DEC-ONBOARD-007, M13_TICKETS.md 005, and the accepted M1 account
definition (core/models.py FinancialAccount with its existing
ACCOUNT_TYPE_CHOICES / ACCOUNT_OWNERSHIP_CHOICES taxonomy and the reviewed
FinancialAccountForm rules in core/forms.py). The guide asks one question —
where customers usually send payments — and lets the owner choose one
existing account or add one by nickname, type and business or personal
ownership, or Skip for now:

- existing account first: the menu shows the accounts active in this book
  right now (never a cached list); a deactivated account fails the choice
  check instead of being reused, and a chosen account is reused exactly as
  it is — the step never edits, deactivates or re-types an existing record
  (rule 5: no silent overwrite);
- adding uses the same reviewed shape as the other guide steps: choose or
  add, never both, and a case-insensitive name match points back at the
  menu instead of recording a duplicate; inside the wizard's transaction a
  race with another page is refused, not duplicated;
- the step collects no bank connection, credentials, account number,
  institution, last-4 digits, opening balance or import — DEC-ONBOARD-007
  leaves opening balances to the existing Accounts review, where balances
  stay unknown until the owner reviews evidence (M6);
- the step posts nothing: no journal entry, no posting, no implicit opening
  zero and no coverage or statement change. FinancialAccount is the same
  definition record the existing Accounts pages manage, so an account added
  here is immediately visible and reviewable there;
- the marker stores only the stable non-secret account id with its saved
  labels, and the id is rechecked on resume: an account deactivated after
  the save drops out of the prefill and the page explains it instead of
  silently reusing it;
- Skip for now records the decision only and creates no account; a saved
  step cannot be re-skipped, and a revisit updates the one marker.
"""
from django import forms

from .models import (ACCOUNT_OWNERSHIP_CHOICES, ACCOUNT_TYPE_CHOICES,
                     BookSetupStep, FinancialAccount)

STEP_KEY = "payment_account"

# POST fields this step owns (checked by the wizard's arrival guard).
# An unchecked radio group is absent from browser submissions. Ownership
# is required by clean() for new accounts and never changes on reuse.
ACCOUNT_FIELDS = ("account_choice", "new_account_name", "account_type")


class SetupAccountForm(forms.Form):
    """The step's form: existing accounts first, a new one only by explicit
    request, with the model's existing type and ownership choices. No
    institution, last-4, account number, credentials or balance field
    exists here (DEC-ONBOARD-007)."""

    account_choice = forms.ModelChoiceField(
        queryset=FinancialAccount.objects.all(),
        required=False, label="Where do customers usually send payments?",
        empty_label="Choose an existing account")
    new_account_name = forms.CharField(
        max_length=200, required=False, label="Or add an account by nickname",
        help_text="Only if the account is not in the list. A nickname like "
                  "\"Business checking\" is enough; existing accounts are "
                  "never duplicated.")
    account_type = forms.ChoiceField(
        choices=ACCOUNT_TYPE_CHOICES, required=False, label="Account type")
    ownership = forms.ChoiceField(
        choices=ACCOUNT_OWNERSHIP_CHOICES, required=False,
        widget=forms.RadioSelect, label="Who does this account belong to?")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["account_choice"].widget.attrs["aria-label"] = \
            "Choose an existing account"
        # Fresh per instantiation, like the client step: the menu shows the
        # accounts that are active right now — never a cached list — and a
        # deactivated account fails the choice check instead of being reused.
        self.fields["account_choice"].queryset = (
            FinancialAccount.objects.filter(is_active=True).order_by("name"))

    def clean(self):
        cleaned = super().clean()
        account = cleaned.get("account_choice")
        new_name = (cleaned.get("new_account_name") or "").strip()
        # Same reviewed rule as the client step and FinancialAccountForm use:
        # choose or add, never both.
        if account is not None and new_name:
            raise forms.ValidationError(
                "Choose an existing account or add a new one, not both.")
        if account is None and not new_name:
            self.add_error("account_choice",
                           "Choose an account or add a new one.")
        if new_name and FinancialAccount.objects.filter(
                name__iexact=new_name).exists():
            self.add_error("new_account_name",
                           "This account already exists. Choose it from the menu.")
        if new_name:
            if not cleaned.get("account_type"):
                self.add_error("account_type", "Choose the account type.")
            if not cleaned.get("ownership"):
                self.add_error("ownership",
                               "Choose business or personal ownership.")
        cleaned["new_account_name"] = new_name
        return cleaned


def saved_account_reference(setup):
    """The step's saved marker data, or {} when the step is unsaved, skipped
    or its data is not the validated mapping this step writes."""
    marker = BookSetupStep.objects.filter(setup=setup, key=STEP_KEY).first()
    if (marker is None or marker.status != BookSetupStep.STATUS_SAVED
            or not isinstance(marker.data, dict)):
        return {}
    return marker.data


def resolve_saved_account(setup):
    """Revalidate the saved account id on resume. Returns (account, problem):
    ``problem`` is "stale" when a saved reference no longer resolves to an
    active account, and None otherwise (an unsaved or skipped step is not a
    problem — the step simply offers the choice again)."""
    reference = saved_account_reference(setup)
    if not reference:
        return None, None
    account = FinancialAccount.objects.filter(pk=reference.get("account_id"),
                                              is_active=True).first()
    if account is None:
        return None, "stale"
    return account, None


def account_step_form(data, business, setup):
    """Prefill from the saved account when it is still active; a deactivated
    saved account drops out of the prefill instead of being silently
    reused. Building the form reads only; it saves nothing."""
    account, _ = resolve_saved_account(setup)
    initial = {}
    if account is not None:
        initial["account_choice"] = account
    return SetupAccountForm(data, initial=initial)


def apply_account_step(business, form):
    """Resolve the chosen account, or add the one the owner named, and
    return the marker's stable references. Runs inside the wizard's atomic
    transaction: any refusal here writes nothing at all."""
    from .onboarding import SetupRefused

    cleaned = form.cleaned_data
    account = cleaned.get("account_choice")
    if account is not None:
        # Reuse exactly this record: no field of an existing account is
        # touched here (rule 5); changes go through the existing Accounts
        # pages, which keep the record's history.
        return _reference(account)
    name = cleaned["new_account_name"]
    # Recheck inside the transaction: another page may have added the same
    # account while this form was open. Books refuses instead of recording
    # a second account with the same name.
    if FinancialAccount.objects.filter(name__iexact=name).exists():
        raise SetupRefused(
            409, "That account was added by another page in the meantime. "
                 "Nothing was saved. Choose it from the menu and try again.")
    account = FinancialAccount.objects.create(
        name=name, account_type=cleaned["account_type"],
        ownership=cleaned["ownership"])
    return _reference(account)


def _reference(account):
    return {"account_id": account.pk, "account_name": account.name,
            "account_type": account.account_type,
            "account_type_label": account.get_account_type_display(),
            "ownership": account.ownership,
            "ownership_label": account.get_ownership_display()}


def wizard_context(business, setup):
    """Read-only context for the step page: the revalidated saved account,
    the accounts already active in this book (review before choosing, with
    a link to the existing Accounts pages), and whether this step was
    skipped. Builds nothing and writes nothing."""
    _, problem = resolve_saved_account(setup)
    marker = BookSetupStep.objects.filter(setup=setup, key=STEP_KEY).first()
    accounts = [{"name": account.name,
                 "type_label": account.get_account_type_display(),
                 "ownership_label": account.get_ownership_display()}
                for account in FinancialAccount.objects.filter(
                    is_active=True).order_by("name")]
    return {"problem": problem,
            "saved": saved_account_reference(setup),
            "skipped": marker is not None and marker.status == BookSetupStep.STATUS_SKIPPED,
            "accounts": accounts,
            "accounts_url": _accounts_url()}


def _accounts_url():
    from django.urls import reverse
    return reverse("account_list")
