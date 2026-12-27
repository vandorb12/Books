"""Owner pairing is available only on a new private native installation."""
import hashlib
import secrets

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import SetPasswordForm
from django.db import IntegrityError, transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import path
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from core.models import BookSetup, Business
from .urls import urlpatterns as normal_routes


class FirstOwnerForm(SetPasswordForm):
    code = forms.CharField(label="Installation code", max_length=100,
                           widget=forms.PasswordInput(attrs={"autocomplete": "off"}))
    business = forms.CharField(label="Business name", max_length=200)
    field_order = ["code", "business", "new_password1", "new_password2"]

    def clean_code(self):
        digest = hashlib.sha256(self.cleaned_data["code"].encode()).hexdigest()
        if not secrets.compare_digest(digest, settings.BOOKS_PAIRING_HASH):
            raise forms.ValidationError("Check the installation code from the package builder.")
        return ""


def available():
    return not get_user_model().objects.exists() and not Business.objects.exists()


@never_cache
@sensitive_post_parameters()
@require_http_methods(["GET", "POST"])
def setup(request):
    if getattr(settings, "BOOKS_SERVE_MODE", "") == "expert-http" or not available():
        raise Http404
    owner = get_user_model()(username="owner")
    form = FirstOwnerForm(owner, request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                # Fixed unique username serializes concurrent claims. All writes
                # roll back together. The setup row is created in this same
                # transaction, so a fresh book is durably marked for its first
                # sign-in invitation (M13-001, DEC-ONBOARD-002) with no later
                # background step.
                user = form.save(commit=False)
                user.save(force_insert=True)
                if get_user_model().objects.exclude(pk=user.pk).exists() or Business.objects.exists():
                    raise Http404
                business = Business.objects.create(name=form.cleaned_data["business"])
                BookSetup.objects.create(business=business)
        except IntegrityError:
            if not available():
                raise Http404
            raise
        return redirect("login")
    policy = None
    if getattr(settings, "BOOKS_SERVE_MODE", "") == "builtin" and request.is_secure():
        from core.network_client import exchange
        try:
            policy = exchange({"action": "status", "peer": request.META.get("REMOTE_ADDR", ""),
                               "local": request.META.get("SERVER_NAME", "")})
        except (OSError, ValueError):
            # Pairing grants no network privileges. A failed lookup must not lock out setup.
            pass
    return render(request, "registration/first_owner.html", {"form": form, "network_policy": policy})


@never_cache
def entry(request):
    if available():
        return redirect("native_setup")
    from core.views import home
    return home(request)


def network_settings(request):
    from core.network_admin import network_admin
    return network_admin(request)


urlpatterns = [path("", entry), path("setup/", setup, name="native_setup"),
               path("network/", network_settings, name="network_admin"), *normal_routes]
