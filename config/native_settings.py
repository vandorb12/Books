"""Only the dedicated native launcher selects this configuration."""
from .settings import *  # noqa: F403
import os

ROOT_URLCONF = "config.native_urls"
BOOKS_PAIRING_HASH = os.environ["BOOKS_PAIRING_HASH"]
SESSION_COOKIE_NAME = "__Host-books"
CSRF_COOKIE_NAME = "__Host-books-csrf"

# M12-008 built-in HTTPS (DEC-NET-001, DEC-NET-012): the launcher terminates TLS at its
# own approved listener, so this configuration never trusts a forwarded protocol header.
# A request that only claims `X-Forwarded-Proto: https` stays insecure, is redirected,
# and cannot set a Secure cookie. A proxy installation keeps the shared proxy setting.
BOOKS_SERVE_MODE = os.environ.get("BOOKS_SERVE_MODE", "proxy")
if BOOKS_SERVE_MODE == "builtin":
    SECURE_PROXY_SSL_HEADER = None

if BOOKS_SERVE_MODE == "expert-http":
    import installation
    _profile = os.environ.get("BOOKS_PROFILE", "/etc/books/installation.json")
    if not installation.expert_http(_profile, installation.load_profile(_profile)):
        raise RuntimeError("Explicit protected HTTP acknowledgement required.")
    BOOKS_HTTP_ACKNOWLEDGED = True
    SECURE_PROXY_SSL_HEADER = None
    SECURE_SSL_REDIRECT = SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = False
    SECURE_HSTS_SECONDS = 0
    SESSION_COOKIE_NAME = "books-insecure"
    CSRF_COOKIE_NAME = "books-insecure-csrf"
    # A captured HTTP session must not authenticate against the HTTPS service.
    SECRET_KEY = "expert-http/" + SECRET_KEY
    SILENCED_SYSTEM_CHECKS = ["security.W004", "security.W008", "security.W012", "security.W016"]



def connection_help(request):
    if BOOKS_SERVE_MODE == "expert-http":
        return {"insecure_transport": True}
    if BOOKS_SERVE_MODE != "builtin" or not request.is_secure():
        return {}
    from ipaddress import ip_address
    records = []
    host = None
    for item in ALLOWED_HOSTS:
        try:
            address = ip_address(item.strip("[]"))
        except ValueError:
            host = item
        else:
            records.append(("A" if address.version == 4 else "AAAA", str(address)))
    if not host:
        return {}
    return {"private_name": host, "dns_records": records,
            "using_name": request.get_host().lower().split(":")[0] == host}


TEMPLATES[0]["OPTIONS"]["context_processors"].append("config.native_settings.connection_help")
