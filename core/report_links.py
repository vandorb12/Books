"""M11-004 navigation helpers for report coverage resolution links.

Controlling ticket: ``M11_TICKETS.md`` 004 ("003 issue identities ->
filtered existing review screens with safe return to same report. Explain
evidence-only notices. Verify statement and expense examples. Stale targets
handled. No GET posts, reconciles, applies or clears a warning.").

This module is presentation/navigation only. It builds query strings, checks
that a return destination is a local report URL, and parses the read-only
record-id filters the existing review screens accept. It reads no model, makes
no judgment about coverage or amounts, and never writes anything. The review
views still own every query they perform; a malformed or stale filter simply
shows a clear empty/missing state with a way back to the report. An unreadable
return value or an unreadable id — including one urlsplit cannot parse, one
that opens with several slashes, one written in non-ASCII digits, or one too
large for the database to compare — is refused as unreadable rather than
guessed at, converted, or raised.
"""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme, urlencode

RETURN_PARAM = "return_to"
MAX_RETURN_LENGTH = 2000
MAX_FILTER_IDS = 500

#: The largest record id the book's database can compare against a primary key
#: (SQLite's signed 64-bit INTEGER). A larger number is refused as unreadable
#: instead of being converted and handed to a query that cannot hold it.
MAX_RECORD_ID = 2 ** 63 - 1
MAX_ID_DIGITS = 19

#: Plain ASCII decimal digits only. ``str.isdigit()`` is also true for Unicode
#: digits (``٣``, ``１``) and digit-like characters (``²``), which are not the
#: ids this book records and would be silently reinterpreted or crash.
_ASCII_DIGITS = re.compile(r"[0-9]+")


def safe_return_value(raw, request=None) -> str:
    """Return ``raw`` only when it is a safe in-app Reports destination.

    A return link must stay on this site and inside ``/reports/`` so a crafted
    query can never send the owner to another host, scheme, or a route outside
    the report pages. Dot segments, backslashes and control characters are
    refused rather than normalized. Nothing is guessed: an invalid value is
    dropped and the review screen simply shows no report-return link.
    """
    try:
        return _safe_return_value(raw, request)
    except ValueError:
        # A value urlsplit itself cannot parse (an invalid bracketed host or a
        # bad port) is an unreadable return, not a failure: it is refused here
        # so a crafted query never turns a review screen into an error page.
        return ""


def _safe_return_value(raw, request=None) -> str:
    raw = (raw or "").strip()
    if not raw or len(raw) > MAX_RETURN_LENGTH:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in unquote(raw)):
        return ""
    if "\\" in raw:
        return ""
    # One ordinary absolute path on this site, and nothing else. Any value
    # that opens with two or more slashes (``//host/…``, ``///reports/``) is
    # authority-relative rather than a path on this site, so it is refused
    # before parsing instead of being read as a local path.
    if not raw.startswith("/") or raw.startswith("//"):
        return ""
    split = urlsplit(raw)
    if split.scheme or split.netloc:
        return ""
    if split.path not in ("/reports",) and not split.path.startswith("/reports/"):
        return ""
    decoded = unquote(split.path)
    if "\\" in decoded or decoded.startswith("//"):
        return ""
    # The decoded path must carry the same local report prefix the raw one
    # claimed: an encoded detour is refused, not followed.
    if decoded not in ("/reports",) and not decoded.startswith("/reports/"):
        return ""
    parts = decoded.split("/")[1:]
    if parts and parts[-1] == "":
        parts = parts[:-1]
    if not parts or any(part in ("", ".", "..") for part in parts):
        # An empty segment (a doubled slash) or a dot segment could resolve
        # somewhere other than the report the query named.
        return ""
    if request is not None:
        if not url_has_allowed_host_and_scheme(
                raw, allowed_hosts={request.get_host()},
                require_https=request.is_secure()):
            return ""
    return raw


def safe_return_url(request) -> str:
    """The validated ``return_to`` query value on this request, or ``""``."""
    return safe_return_value(request.GET.get(RETURN_PARAM), request)


def with_return(url: str, return_to: str = "") -> str:
    """Append the validated return destination to an existing in-app URL."""
    return_to = safe_return_value(return_to)
    if not return_to:
        return url
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{urlencode({RETURN_PARAM: return_to})}"


def review_url(url_name: str, *, args=None, params=None, return_to: str = "") -> str:
    """One plain GET review URL carrying its read-only filters and return."""
    base = reverse(url_name, args=args or [])
    clean = {key: value for key, value in (params or {}).items()
             if value not in (None, "")}
    url = f"{base}?{urlencode(clean)}" if clean else base
    return with_return(url, return_to)


def parse_id_list(request, param: str) -> dict:
    """Parse read-only integer-id filters such as ``movement_ids=11,12``.

    Accepts repeated parameters and comma-separated values, drops unreadable
    or non-positive tokens, and keeps the first occurrence order. A malformed
    filter is never treated as "show everything": the caller shows an explicit
    empty/missing state and the report-return link instead.
    """
    values = request.GET.getlist(param)
    active = param in request.GET
    ids: list = []
    seen: set = set()
    malformed = False
    if active:
        for value in values:
            for token in (value or "").split(","):
                token = token.strip()
                if not token:
                    continue
                number = _record_id(token)
                if number is None:
                    malformed = True
                    continue
                if number not in seen:
                    seen.add(number)
                    ids.append(number)
        if len(ids) > MAX_FILTER_IDS:
            ids = ids[:MAX_FILTER_IDS]
            malformed = True
    return {
        "active": active,
        "param": param,
        "ids": ids,
        "malformed": malformed,
        "no_valid_ids": bool(active and not ids),
    }


def _record_id(token: str) -> int | None:
    """The record id a token names, or ``None`` when it names none.

    Only plain ASCII decimal digits within the database's integer bound count.
    Unicode digits and digit-like characters are refused rather than converted
    (``int("٣")`` quietly reads as 3 and ``int("²")`` raises), and an oversized
    token is refused on its length before it is converted, so a number SQLite
    cannot hold never reaches a query.
    """
    if not _ASCII_DIGITS.fullmatch(token) or len(token) > MAX_ID_DIGITS:
        return None
    number = int(token)
    if number <= 0 or number > MAX_RECORD_ID:
        return None
    return number


def carry_query(ids_param: str = "", ids=None, return_to: str = "") -> str:
    """The ``&...`` suffix that preserves this filter across page links."""
    pairs = []
    if ids_param and ids:
        pairs.append((ids_param, ",".join(str(value) for value in ids)))
    if return_to:
        pairs.append((RETURN_PARAM, return_to))
    return ("&" + urlencode(pairs)) if pairs else ""


def filter_context(*, param: str, parsed: dict, matched_ids, missing_ids,
                   return_url: str = "", total_count=None) -> dict:
    """One template context record for a filtered review screen.

    ``matched_ids`` and ``missing_ids`` are decided from the existing screen's
    own records; this helper only labels the state. A missing id can mean the
    report is stale or the referenced record was resolved/removed; the page
    says so plainly and never invents a replacement.
    """
    return {
        "active": parsed["active"],
        "param": param,
        "ids": parsed["ids"],
        "requested_count": len(parsed["ids"]),
        "matched_count": len(matched_ids),
        "missing_ids": list(missing_ids),
        "missing_count": len(missing_ids),
        "malformed": parsed["malformed"],
        "no_valid_ids": parsed["no_valid_ids"],
        "return_url": return_url,
        "carry_query": carry_query(param, parsed["ids"], return_url),
        "total_count": total_count,
    }
