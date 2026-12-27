"""M10-003 A: login context for week-change attribution.

Controlling documents: M10_003_TICKET.md section A, PERMISSIONS.md (logical
schema: login context), M0_TECHNICAL_PLAN.md Access, DEC-AUTH-001,
AGENTS.md rule 5.

A successful sign-in mints one independent random UUID (``login_reference``)
for that login and records the optional friendly browser name the owner chose
(``browser_label``). Both live in the session for the length of that login and
are copied onto each accepted week-change receipt by ``core.week_changes``.

Guardrails:
* The reference is a fresh ``uuid.uuid4()``. It is never derived from the auth
  session key, the CSRF value, a password, or any fingerprint.
* The browser name is untrusted display text. It is cleaned to a single bounded
  printable line, escaped on output, and never grants or denies access.
* Remembering a name is opt-in and stored in a small cookie (bounded expiry,
  HttpOnly, SameSite=Lax, Secure when the request or session policy is HTTPS).
  The cookie only prefills the sign-in field: a week command never reads it, so
  sign-in and saved facts work with device-recognition cookies disabled and
  with JavaScript off.
* Nothing here is logged, and no login reference or browser name is written to
  financial exports or customer invoices.
* Sessions created before this feature carry no context. They keep working
  with an empty fallback until the owner signs in again.
"""

import re
import uuid
from urllib.parse import quote, unquote

from django.conf import settings

# Same bound as ``WeekChangeReceipt.browser_label`` so a displayed name is
# always a name the receipt column can hold.
MAX_LABEL_LENGTH = 120

# Cookie names. The label cookie is display data only: it is never read by a
# write path and never checked for authorization.
BROWSER_LABEL_COOKIE = "books_browser_label"
# Bounded expiry: a remembered friendly name is a convenience, not a record.
BROWSER_LABEL_MAX_AGE = 60 * 60 * 24 * 90  # 90 days

# Session keys written at sign-in and read by the week commands.
SESSION_LOGIN_REFERENCE = "login_reference"
SESSION_BROWSER_LABEL = "browser_label"

# Display wording for rows whose attribution was never recorded. Rows created
# before audit receipts existed (pre-0062) and receipts written by a session
# that predates login context are described honestly, never guessed.
ATTRIBUTION_NOT_RECORDED = "Attribution not recorded"
LOGIN_CONTEXT_NOT_RECORDED = "Login context not recorded"

# Control characters (including NUL, ESC and DEL) cannot survive in a label.
_CONTROL_RUN = re.compile(r"[\x00-\x1f\x7f]+")


def new_login_reference():
    """A fresh independent random audit reference for one login."""
    return str(uuid.uuid4())


def clean_browser_label(value):
    """Clean untrusted label text without ever refusing a sign-in.

    Whitespace runs (including newlines and tabs) collapse to one space,
    non-printable characters are removed, and the result is bounded. The output
    is what ``core.week_changes._clean_browser_label`` accepts unchanged, and
    templates escape it again on display.
    """
    if value is None or not isinstance(value, str):
        return ""
    text = _CONTROL_RUN.sub(" ", value)
    text = "".join(ch for ch in text if ch.isprintable())
    return " ".join(text.split())[:MAX_LABEL_LENGTH]


def start_login_context(request, *, label=""):
    """Record this login's audit context in the session.

    Call after ``django.contrib.auth.login()``: ``login()`` cycles the session
    key, and the context must survive that cycle. The auth session key itself
    is never stored on any receipt — only this independent UUID. The optional
    browser name is cleaned here, so the same value reaches the session, the
    opt-in cookie and every receipt of this login.
    """
    reference = new_login_reference()
    label = clean_browser_label(label)
    request.session[SESSION_LOGIN_REFERENCE] = reference
    request.session[SESSION_BROWSER_LABEL] = label
    return reference


def login_reference_for(request):
    """This login's reference, or "" for a session predating this feature."""
    return request.session.get(SESSION_LOGIN_REFERENCE, "")


def browser_label_for(request):
    """The name the owner chose at this sign-in, or "" when none was given."""
    return clean_browser_label(request.session.get(SESSION_BROWSER_LABEL, ""))


def week_login_context(request):
    """The pair every 002 week command receives from the authenticated session."""
    return {
        "login_reference": login_reference_for(request),
        "browser_label": browser_label_for(request),
    }


def remembered_browser_label(request):
    """The opt-in cookie's name, for prefilling the sign-in field only."""
    return clean_browser_label(unquote(request.COOKIES.get(BROWSER_LABEL_COOKIE, "")))


def _label_cookie_flags(request):
    """Transport flags for the opt-in cookie.

    HttpOnly (no JavaScript is needed to sign in), SameSite=Lax, a bounded
    expiry, and Secure whenever the session cookie policy or this request is
    HTTPS (M0_TECHNICAL_PLAN.md: the app runs behind an HTTPS-terminating
    proxy, where ``SESSION_COOKIE_SECURE`` is on).
    """
    secure = bool(getattr(settings, "SESSION_COOKIE_SECURE", False)) or request.is_secure()
    return {
        "max_age": BROWSER_LABEL_MAX_AGE,
        "httponly": True,
        "secure": secure,
        "samesite": "Lax",
        "path": "/",
    }


def remember_label_requested(request):
    """The sign-in form's opt-in box. Unticked means forget."""
    return request.POST.get("remember_label") == "on"


def apply_browser_label_choice(request, response, *, label, remember):
    """Opt-in persistence, written on the sign-in response.

    Checked with a name stores (or changes) the remembered name; anything else
    forgets it. The cookie only prefills the next sign-in form: no write path
    reads it, so nothing about saving work depends on it.
    """
    label = clean_browser_label(label)
    if remember and label:
        response.set_cookie(BROWSER_LABEL_COOKIE, quote(label, safe=""),
                            **_label_cookie_flags(request))
    else:
        response.delete_cookie(BROWSER_LABEL_COOKIE, path="/")


# Which seam wrote the receipt. An ordinary edit came from the week page; an
# invoice-originated change came through the invoice's own correction seam, and
# saying so keeps that history readable (M10_003_TICKET A and B).
SEAM_WORDING = {
    "invoice-revision": "invoice correction",
    "funded-correction": "funded invoice correction",
}


def audit_reference(receipt):
    """Plain-language abbreviated reference for one accepted week change.

    The short prefix of the login's random UUID distinguishes simultaneous
    logins, including two logins that chose the same browser name. An
    invoice-originated row also names the seam that changed it. Labels are
    untrusted text: the template escapes them again on display.
    """
    if receipt is None:
        return ATTRIBUTION_NOT_RECORDED
    label = clean_browser_label(receipt.browser_label)
    reference = (receipt.login_reference or "").strip()
    short = reference.replace("-", "")[:8]
    via = SEAM_WORDING.get((getattr(receipt, "source", "") or "").strip())

    head = [part for part in (label, via) if part]
    if short:
        tail = f"login {short}" if label else f"login {short} · no browser name"
    else:
        if not head:
            return LOGIN_CONTEXT_NOT_RECORDED
        tail = LOGIN_CONTEXT_NOT_RECORDED
    return " · ".join(head + [tail])


def attach_week_attribution(ww, adjustments, events):
    """Attach each row's audit reference in one receipt query.

    Receipts link the rows they created through ``adjustment_ids`` and
    ``event_ids``, so one query per rendered page maps every saved adjustment
    and every history event to its receipt. Rows with no receipt (created
    before audit receipts existed) keep the honest fallback wording. No query
    runs per row.
    """
    from .models import WeekChangeReceipt

    by_row = {}
    for receipt in WeekChangeReceipt.objects.filter(work_week_id=ww.pk):
        for row_id in receipt.adjustment_ids or []:
            by_row[("adj", row_id)] = receipt
        for row_id in receipt.event_ids or []:
            by_row[("event", row_id)] = receipt
    from .models import InvoiceSourceChange
    from .week_changes import INVOICE_WORK_CATEGORY, OP_INVOICE_CORRECTION, invoice_submission_id

    # Earlier invoice corrections recorded the week's Monday as a
    # placeholder. Keep the stored evidence, but only show Monday as an
    # actual service day when the reviewed change confirms that date.
    dated_mondays = None
    for adj in adjustments:
        receipt = by_row.get(("adj", adj.pk))
        adj.attribution = audit_reference(receipt)
        adj.activity_day = adj.service_date
        if adj.service_date != ww.service_start_date:
            continue
        if receipt is None:
            if adj.category == INVOICE_WORK_CATEGORY:
                adj.activity_day = None
        elif receipt.operation == OP_INVOICE_CORRECTION:
            if dated_mondays is None:
                sources = InvoiceSourceChange.objects.filter(kind="work", source_id=ww.pk)
                dated_mondays = {
                    invoice_submission_id(revision_id, ww.pk)
                    for revision_id, after in sources.values_list("revision_id", "after")
                    if after.get("correction_day") == ww.service_start_date.isoformat()
                }
            if receipt.submission_id not in dated_mondays:
                adj.activity_day = None
    for event in events:
        event.attribution = audit_reference(by_row.get(("event", event.pk)))
    return by_row
