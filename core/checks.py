"""Production security system checks (deploy checks).

Controlling documents: M0_TECHNICAL_PLAN.md (authentication/private data,
deployment checklist gate) and M1_REMEDIATION.md F-3 ("Keep production
security checks meaningful").

Like Django's own security checks, these are registered as **deploy**
checks: they run under ``manage.py check --deploy`` (the production
deployment gate) but not under the everyday ``manage.py check`` / test
runner, where the dev fallback key is a supported convenience. The
fail-closed behavior for a missing key is enforced separately, at settings
import time in config/settings.py, so production cannot start without a
strong DJANGO_SECRET_KEY even without running checks.
"""

from django.conf import settings
from django.core.checks import Error, register, Tags

# Must match the dev fallback in config/settings.py.
DEV_FALLBACK_SECRET_KEY = "dev-insecure-key-change-me"
MIN_SECRET_KEY_LENGTH = 32

E = "core.E"


@register(Tags.security, deploy=True)
def production_security_checks(app_configs, **kwargs):
    """Verify the production (DEBUG off) security baseline."""
    if getattr(settings, "DEBUG", True):
        return []  # development: checks do not apply

    errors = []

    # --- Signing key (fail closed) -----------------------------------------
    key = getattr(settings, "SECRET_KEY", "")
    if not key:
        errors.append(Error(
            f"{E}001: SECRET_KEY is empty in production. Set a strong "
            "DJANGO_SECRET_KEY via a protected local file "
            "(M0_TECHNICAL_PLAN.md).",
            id=f"{E}001",
        ))
    elif key == DEV_FALLBACK_SECRET_KEY:
        errors.append(Error(
            f"{E}002: SECRET_KEY is the development fallback key and must "
            "never be used on the deployment host (M1 review F-3).",
            id=f"{E}002",
        ))
    elif len(key) < MIN_SECRET_KEY_LENGTH:
        errors.append(Error(
            f"{E}003: SECRET_KEY is shorter than {MIN_SECRET_KEY_LENGTH} "
            "characters; use a strong, unique key.",
            id=f"{E}003",
        ))

    # --- Hosts ---------------------------------------------------------------
    hosts = getattr(settings, "ALLOWED_HOSTS", [])
    if not hosts:
        errors.append(Error(
            f"{E}004: ALLOWED_HOSTS must be set explicitly in production.",
            id=f"{E}004",
        ))
    elif "*" in hosts:
        errors.append(Error(
            f"{E}005: ALLOWED_HOSTS contains '*' and is not acceptable in "
            "production for a single-owner installation.",
            id=f"{E}005",
        ))

    # DEC-NET-012. Only the dedicated launcher with the protected file
    # checked again in native_settings may depart from the HTTPS contract.
    if (getattr(settings, "BOOKS_SERVE_MODE", "") == "expert-http"
            and getattr(settings, "BOOKS_HTTP_ACKNOWLEDGED", False) is True
            and getattr(settings, "SECURE_PROXY_SSL_HEADER", None) is None):
        return errors

    # --- HTTPS, either direct (M12-008) or behind a trusted reverse proxy ---
    if not getattr(settings, "SECURE_SSL_REDIRECT", False):
        errors.append(Error(
            f"{E}006: SECURE_SSL_REDIRECT must be enabled in production; "
            "HTTPS is required at launch (M0_TECHNICAL_PLAN.md).",
            id=f"{E}006",
        ))
    header = getattr(settings, "SECURE_PROXY_SSL_HEADER", None)
    if getattr(settings, "BOOKS_SERVE_MODE", "proxy") == "builtin":
        if header is not None:
            errors.append(Error(
                "Built-in HTTPS must leave SECURE_PROXY_SSL_HEADER unset.",
                id=f"{E}011",
            ))
    elif getattr(settings, "SECURE_SSL_REDIRECT", False) and not header:
        errors.append(Error(
            f"{E}007: SECURE_PROXY_SSL_HEADER must map the reverse proxy's "
            "X-Forwarded-Proto header; without it SECURE_SSL_REDIRECT "
            "redirects in a loop behind an HTTPS-terminating proxy "
            "(M1 review F-3).",
            id=f"{E}007",
        ))

    # --- Cookies and HSTS ------------------------------------------------------
    if not getattr(settings, "SESSION_COOKIE_SECURE", False):
        errors.append(Error(
            f"{E}008: SESSION_COOKIE_SECURE must be enabled in production.",
            id=f"{E}008",
        ))
    if not getattr(settings, "CSRF_COOKIE_SECURE", False):
        errors.append(Error(
            f"{E}009: CSRF_COOKIE_SECURE must be enabled in production.",
            id=f"{E}009",
        ))
    if not getattr(settings, "SECURE_HSTS_SECONDS", 0):
        errors.append(Error(
            f"{E}010: SECURE_HSTS_SECONDS must be set in production.",
            id=f"{E}010",
        ))

    return errors
