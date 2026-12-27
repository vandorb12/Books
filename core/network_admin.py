"""M12-010 browser approval or denial of pending interface/subnet pairs.

Web half of DEC-NET-004: pending networks are approved or denied only from
an already approved route. Under DEC-NET-005 and PERMISSIONS.md (Network
administration under DEC-NET-005) the owner role alone does not authorize
network changes: the backend's revocable web grant (status.web) must be
active even for the owner, every consequential change re-enters the owner
password, and the request travels only over a direct HTTPS connection to
the built-in server. Enabling, revoking or changing the grant, the policy
or HTTP stays in the authenticated console (DEC-NET-012); this page offers
none of those controls.
"""
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

MAX_PAIR_LEN = 64
MAX_REVISION_LEN = 128

_UNAVAILABLE = "Network decision unavailable. Refresh the page or use the console menu."
_STALE = "The pending list or approval window changed. Nothing was sent. Refresh the page."
_NO_GRANT = "Browser network administration is not enabled on this installation. Use the authenticated console menu."
_NOT_DIRECT = "Network administration needs a direct HTTPS connection to the built-in server."
_NOT_SOLE = "Network administration is limited to the single active owner account."
_BAD_REQUEST = "Unknown request. Nothing was sent."
_BAD_PASSWORD = "Password confirmation failed. Nothing was sent."


def _direct_builtin(request):
    """HTTPS direct to the built-in server, with no forwarded IP."""
    if getattr(settings, "BOOKS_SERVE_MODE", "") != "builtin":
        return False
    if not request.is_secure():
        return False
    forwarded = ("HTTP_X_FORWARDED_FOR", "HTTP_X_REAL_IP", "HTTP_CLIENT_IP", "HTTP_FORWARDED")
    return not any(name in request.META for name in forwarded)


def _sole_owner(request):
    """The logged-in active sole username owner of this installation."""
    if not (request.user.is_authenticated and request.user.is_active):
        return False
    return request.user.username == "owner" and get_user_model().objects.count() == 1


def _status(request, exchange):
    return exchange({
        "action": "status",
        "peer": request.META.get("REMOTE_ADDR", ""),
        "local": request.META.get("SERVER_NAME", ""),
    })


def _pairs(rows):
    result = []
    if isinstance(rows, list):
        for row in rows:
            if (isinstance(row, dict)
                    and isinstance(row.get("interface"), str)
                    and isinstance(row.get("subnet"), str)
                    and row["interface"] and row["subnet"]):
                result.append({"interface": row["interface"], "subnet": row["subnet"]})
    return result


@never_cache
@sensitive_post_parameters("password")
@require_http_methods(["GET", "POST"])
@login_required
def network_admin(request):
    from .network_client import exchange

    def page(guidance, status=200, **extra):
        context = {"guidance": guidance}
        context.update(extra)
        return render(request, "core/network_admin.html", context, status=status)

    if not _direct_builtin(request):
        return page(_NOT_DIRECT, status=403)
    if not _sole_owner(request):
        return page(_NOT_SOLE, status=403)

    if request.method != "POST":
        try:
            status = _status(request, exchange)
        except (ValueError, OSError):
            return page(_UNAVAILABLE)
        if not status.get("web"):
            return page(_NO_GRANT, status=403)
        return page(None,
                    policy=status.get("policy"),
                    revision=status.get("revision"),
                    pending=_pairs(status.get("pending")),
                    approved=_pairs(status.get("approved")),
                    denied=_pairs(status.get("denied")))

    action = request.POST.get("action")
    if action not in ("approve", "deny"):
        return page(_BAD_REQUEST, status=400)
    interface = request.POST.get("interface", "")
    subnet = request.POST.get("subnet", "")
    revision = request.POST.get("revision", "")
    if not (isinstance(interface, str) and isinstance(subnet, str) and isinstance(revision, str)
            and interface and subnet and revision
            and len(interface) <= MAX_PAIR_LEN and len(subnet) <= MAX_PAIR_LEN
            and len(revision) <= MAX_REVISION_LEN):
        return page(_BAD_REQUEST, status=400)
    if not request.user.check_password(request.POST.get("password", "")):
        return page(_BAD_PASSWORD, status=403)

    # The backend re-checks the grant, revision and pair against a fresh
    # status before any decision is submitted.
    try:
        status = _status(request, exchange)
    except (ValueError, OSError):
        return page(_UNAVAILABLE)
    if not status.get("web"):
        return page(_NO_GRANT, status=403)
    pending = _pairs(status.get("pending"))
    if status.get("revision") != revision:
        return page(_STALE)
    if not any(p["interface"] == interface and p["subnet"] == subnet for p in pending):
        return page(_STALE)

    try:
        exchange({
            "action": action,
            "peer": request.META.get("REMOTE_ADDR", ""),
            "local": request.META.get("SERVER_NAME", ""),
            "interface": interface,
            "subnet": subnet,
            "revision": revision,
        })
    except (ValueError, OSError):
        return page(_UNAVAILABLE)
    return redirect(request.path)
