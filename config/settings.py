"""Django settings for the bookkeeping and invoicing app.

Design references: M0_TECHNICAL_PLAN.md (owner-accepted stack and security
baseline) and M1_TICKET.md (this milestone's boundary).

- One owner account, session auth, no public signup, no admin site.
- SQLite (WAL) single file; no database server.
- v1 templates load no third-party resources.
"""

import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent

DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"

# --- Secrets ---------------------------------------------------------------
# Fail closed (M1 review F-3; M0_TECHNICAL_PLAN.md: "Use protected local
# files ... for the Django signing key ... not committed configuration"): in
# production (DEBUG off) a strong DJANGO_SECRET_KEY is mandatory and the app
# refuses to start without it. In local development a fixed dev fallback is
# allowed for convenience; it must never be used on the deployment host.
DEV_FALLBACK_SECRET_KEY = "dev-insecure-key-change-me"
SECRET_KEY = (os.environ.get("DJANGO_SECRET_KEY") or "").strip()
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = DEV_FALLBACK_SECRET_KEY
    else:
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY must be set to a strong key when DJANGO_DEBUG=0. "
            "Provide it via a protected local file (systemd EnvironmentFile / "
            "Compose secret) per M0_TECHNICAL_PLAN.md."
        )
ALLOWED_HOSTS = [h for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h]

# --- Applications ----------------------------------------------------------
# No django.contrib.admin: the owner uses the web UI; recovery follows the
# technical plan via local server access (M1 ticket D-9).
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "core",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# --- Database --------------------------------------------------------------
# SQLite in WAL mode on a local persistent filesystem (technical plan).
# DJANGO_DATA_DIR moves the database (and future protected document storage)
# outside the Git checkout in deployment, as required by
# M0_TECHNICAL_PLAN.md ("SQLite and private documents live on local
# persistent storage outside the Git checkout"). The default keeps local
# development convenient; the directory is created on first use.
DATA_DIR = Path(os.environ.get("DJANGO_DATA_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": DATA_DIR / "db.sqlite3",
        "OPTIONS": {"timeout": 5},  # short wait for the WAL write lock
        # DJANGO_TEST_DB lets a test run use an isolated SQLite file so it does
        # not contend with a live database or a leftover test_db file. When
        # unset, Django's default test database behavior is unchanged.
        "TEST": ({"NAME": os.environ["DJANGO_TEST_DB"]} if os.environ.get("DJANGO_TEST_DB") else {}),
    }
}

# --- Auth and sessions -----------------------------------------------------
# One owner account at launch (DEC-SEC-001). No public signup.
AUTHENTICATION_BACKENDS = ["django.contrib.auth.backends.ModelBackend"]
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "login"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 12}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

SESSION_COOKIE_AGE = 60 * 60 * 8  # session expiry (technical plan)
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True

# Cache used by core.views.throttled_login for failed-attempt counting.
CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "lm"}
}

# --- Security defaults (active when DEBUG is off, i.e. behind the proxy) ---
if not DEBUG:
    SECURE_SSL_REDIRECT = True
    # Trusted-proxy configuration (M1 review F-3): the app runs behind an
    # HTTPS-terminating reverse proxy (M0_TECHNICAL_PLAN.md, Access section).
    # Trust the proxy's protocol header so a request that arrives as plain
    # HTTP carrying X-Forwarded-Proto: https is treated as secure. Without
    # this, SECURE_SSL_REDIRECT would redirect endlessly (proxy terminates
    # TLS, forwards HTTP, app redirects again) — a redirect loop.
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 60 * 60 * 24
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "same-origin"
    X_FRAME_OPTIONS = "DENY"

# --- Time ------------------------------------------------------------------
USE_TZ = True
# Storage remains canonical UTC (USE_TZ=True). TIME_ZONE drives naive form-input
# interpretation and template `localtime` display. America/Los_Angeles was the
# owner-approved display zone recorded during third-round review.
TIME_ZONE = "America/Los_Angeles"

LANGUAGE_CODE = "en-us"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

STATIC_URL = "static/"
# v1 uses no third-party static assets; no STATICFILES_DIRS needed yet.
