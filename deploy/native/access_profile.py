"""Offline installation access-profile editor (M12-010).

A single deliberate, transactional edit of the root-controlled installation
profile that lives outside book storage. Codex owns everything around this
function: the authenticated console caller, stopping the service, the profile
lock, the first-boot markers, the live IPv4 probe callback and the restart.
This module only validates a proposed serving configuration and swaps the
profile atomically, or leaves the previous one exactly as it was.

Contract: DEC-NET-001 ("The present single-host proxy profile remains valid for
existing installs"; "Advanced settings must let the owner disable IPv6 access to
the built-in Books listener. Leave the guest OS network configuration alone"),
DEC-NET-003 (balanced network changes: an address change stays within the
approved private network) and DEC-NET-009 (downtime and recovery review, which
this offline editor deliberately does not attempt: no service is touched, no
network is probed here, and the restart stays outside the module).

Standard library only, like installation.py, so the edit runs before any Django
import. Money never appears here; the profile carries serving configuration and
installation secrets only.
"""
import ipaddress
import json
import os
import re
import stat
from pathlib import Path

import installation


class AccessProfileError(ValueError):
    """The proposed access-profile change is refused; the current profile stands."""


# A dotted private hostname: at least two labels, each 1..63 characters, letters,
# digits and internal hyphens only, never an empty label and never a bare IP or
# "localhost". installation.load_profile is deliberately looser, so this editor
# enforces the DNS-name boundary itself and still lets load_profile be the final gate.
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def _dotted_hostname(host):
    """Return the normalized dotted hostname, or raise. An empty built-in name is
    handled by the caller; a supplied name must be a real DNS hostname."""
    if host == "localhost" or host.endswith(".localhost") or re.fullmatch(r"[0-9.]+", host):
        raise AccessProfileError("Supply a private DNS hostname")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise AccessProfileError("Supply a DNS hostname, not an IP address")
    if not re.fullmatch(r"[a-z0-9.-]+", host):
        raise AccessProfileError("The hostname uses characters a DNS name cannot carry")
    labels = host.split(".")
    if len(labels) < 2 or any(not _LABEL.fullmatch(label) for label in labels):
        raise AccessProfileError("Supply one dotted hostname with no empty or over-long label")
    return host


def _private_proxy(proxy):
    """One trusted proxy address: a single IPv4 that is RFC1918 or loopback.
    installation.load_profile accepts any IPv4; this editor keeps a change inside
    the private network the owner already approved (DEC-NET-003)."""
    try:
        address = ipaddress.IPv4Address(proxy)
    except (TypeError, ValueError):
        raise AccessProfileError("Expected one trusted private proxy IP")
    if address.is_loopback or any(address in private for private in installation.PRIVATE_V4):
        return str(address)
    raise AccessProfileError("The trusted proxy must be a private RFC1918 or loopback IPv4")


def _refuse_unsafe_path(path):
    """Only edit a regular, root-owned, private profile that no symlink reaches."""
    if path.is_symlink():
        raise AccessProfileError("The installation profile is a symlink")
    for parent in path.parents:
        if parent.is_symlink():
            raise AccessProfileError("The installation profile path passes through a symlink")
    if not path.is_file():
        raise AccessProfileError("There is no installation profile to change")
    if os.name != "posix":
        return
    for target in (path, path.parent):
        try:
            info = target.stat()
        except OSError as problem:
            raise AccessProfileError("The installation profile permissions cannot be read") from problem
        if info.st_uid != os.geteuid():
            raise AccessProfileError("The profile or parent is not owned by the effective user")
        if stat.S_IMODE(info.st_mode) & 0o022:
            raise AccessProfileError("The installation profile or its directory is writable by group or other")


def change(profile_path, *, mode, host="", proxy="", ipv6=True, check_ipv4=None):
    """Validate a proposed serving configuration and commit it atomically.

    Returns the normalized installation.load_profile result of the committed
    profile. On any refusal, or if the candidate fails validation or the swap
    fails, the original profile is left byte-for-byte intact and any partial
    candidate is removed.
    """
    path = Path(profile_path)
    _refuse_unsafe_path(path)

    try:
        original = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as problem:
        raise AccessProfileError("The installation profile cannot be read") from problem
    if not isinstance(original, dict):
        raise AccessProfileError("The installation profile is not an object")

    # The profile being edited must be a currently valid installed installation.
    try:
        installation.load_profile(path)
    except installation.InstallationError as problem:
        raise AccessProfileError(
            "The current installation profile is not valid to change") from problem
    if not str(original.get("installation_id", "")) or not str(original.get("bootstrap", "")):
        raise AccessProfileError(
            "Only an installed profile with a recorded installation id and bootstrap may be changed")

    mode = str(mode).lower()
    if mode not in installation.SERVE_MODES:
        raise AccessProfileError("Unknown serving mode " + str(mode))
    if not isinstance(ipv6, bool):
        raise AccessProfileError("The IPv6 switch must be true or false")

    host = str(host).strip().lower()
    if mode == "builtin":
        if str(proxy).strip():
            raise AccessProfileError("Built-in HTTPS uses no proxy; select proxy mode to keep one")
        proxy_value = ""
        host_value = _dotted_hostname(host) if host else ""
        # DEC-NET-001 lets the owner disable IPv6 on the built-in listener, but only
        # once an operator-provided probe confirms a usable IPv4. The probe itself
        # lives outside this module.
        if not ipv6 and original.get("ipv6", True):
            if check_ipv4 is None:
                raise AccessProfileError(
                    "Disabling IPv6 on the built-in listener requires an IPv4 check")
            if check_ipv4() is not True:
                raise AccessProfileError(
                    "Disabling IPv6 on the built-in listener was refused: no usable IPv4 was confirmed")
    else:
        if not host:
            raise AccessProfileError("Supply just the private DNS hostname")
        host_value = _dotted_hostname(host)
        proxy_value = _private_proxy(proxy)

    # Preserve every unrelated field exactly, including pairing, the recorded
    # installation id and bootstrap, release, network policy and any secret field
    # this release does not name. Only the four edited fields change.
    candidate = dict(original)
    candidate["mode"] = mode
    candidate["host"] = host_value
    candidate["proxy"] = proxy_value
    candidate["ipv6"] = ipv6

    directory = path.parent
    temporary = directory / (path.name + ".tmp")
    original_mode = stat.S_IMODE(path.stat().st_mode)
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(candidate, stream)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as problem:
        raise AccessProfileError("A candidate profile is already pending") from problem
    except OSError as problem:
        _cleanup(temporary)
        raise AccessProfileError("The candidate profile could not be written") from problem

    try:
        os.chmod(temporary, original_mode)
        result = installation.load_profile(temporary)
    except installation.InstallationError as problem:
        _cleanup(temporary)
        raise AccessProfileError("The proposed profile is not valid") from problem
    except OSError as problem:
        _cleanup(temporary)
        raise AccessProfileError("The candidate profile could not be prepared") from problem

    try:
        os.replace(temporary, path)
    except OSError as problem:
        _cleanup(temporary)
        raise AccessProfileError("The profile change could not be committed") from problem
    return result


def _cleanup(temporary):
    try:
        temporary.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass
