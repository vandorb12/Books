"""Reject requests outside the configured HTTPS proxy boundary, then gate the
book behind the local operator maintenance hold (M12-002).

The proxy check runs first and unchanged for a proxy installation. The hold is
consulted before the Django application is consulted, so a frozen book answers
with the 503 maintenance page before anything touches the database. An admitted
request holds the shared admission lock until its response iterable is exhausted
and closed, so a freeze drains the full in-flight lifecycle, streamed responses
included. Entering or leaving maintenance is a local operator action only: no
route or request here can set or clear a hold (PERMISSIONS.md §Authority by
operation).

Under the built-in HTTPS mode (M12-008, DEC-NET-001) there is no proxy: TLS ends
at the launcher's own listener, so this boundary consults no client address and
no forwarded header at all. A spoofed `X-Forwarded-Proto` cannot admit, deny or
secure anything here, and `config.native_settings` refuses to trust it either;
the maintenance gate is unchanged.
"""
import os

try:
    import maintenance
except ImportError:  # repository layout: the launcher modules live in deploy/native
    import sys
    from pathlib import Path
    sys.path.append(str(Path(__file__).resolve().parents[1] / "deploy" / "native"))
    import maintenance

from .wsgi import application as books


def application(environ, start_response):
    if os.environ.get("BOOKS_SERVE_MODE") in ("builtin", "expert-http"):
        # Built-in HTTPS: the listener already proved the connection is TLS on an
        # approved private address. Nothing the client claims about a proxy is read.
        return maintenance.guarded(environ, start_response, books)
    if (environ.get("REMOTE_ADDR") != os.environ["BOOKS_PROXY_IP"]
            or environ.get("HTTP_X_FORWARDED_PROTO") != "https"):
        start_response("403 Forbidden", [("Content-Type", "text/plain")])
        return [b"Use the configured Books HTTPS address."]
    return maintenance.guarded(environ, start_response, books)
