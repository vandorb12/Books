from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .models import Business
from .reminders import decide


@login_required
@require_POST
def change_reminder(request):
    try:
        saved = decide(request.POST.get("token", ""), timezone.now())
    except signing.BadSignature:
        saved = False
    if not saved:
        messages.error(request, "This reminder changed. Review the current list and try again.")
    section = request.POST.get("section")
    page = request.POST.get("page", "")
    if section in {"Billing", "Hours", "Collections", "Bookkeeping"} and page.isdecimal() and len(page) < 8:
        return redirect(f"{reverse('home')}?{section}={int(page)}#{section.lower()}")
    return redirect("home")


class Preferences(forms.ModelForm):
    class Meta:
        model = Business
        fields = ["billing_cadence", "review_from"]
        labels = {"billing_cadence": "Emphasize unfinished billing (Pacific time)",
                  "review_from": "First month to review"}
        widgets = {"review_from": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}
        help_texts = {"review_from": "Choose the first day of a completed month. Earlier signed months still return for recheck."}

    def clean_review_from(self):
        day = self.cleaned_data["review_from"]
        if day.day != 1 or day >= timezone.localdate().replace(day=1):
            raise forms.ValidationError("Choose the first day of a completed month.")
        return day


@login_required
def preferences(request):
    business = Business.objects.first()
    if not business:
        return redirect("business_settings")
    form = Preferences(request.POST or None, instance=business)
    if request.method == "POST" and form.is_valid():
        form.save(commit=False).save(update_fields=["billing_cadence", "review_from", "updated_at"])
        messages.success(request, "Reminder preferences saved.")
        return redirect("home")
    return render(request, "core/form_page.html", dict(title="Reminder preferences",
                  form=form, submit_label="Save preferences", cancel_url="home"))
