"""First-boot network discovery and selection for built-in HTTPS (M12-008).

Standard library only, so the launcher can decide network access before any
listener exists. Discovery runs `ip -j address` through a safe subprocess (a
fixed argument list, never a shell) and parsing is injectable, so the same
pure decision layer is testable with recorded payloads and no network. Only
stable usable private addresses are eligible: RFC1918 IPv4 and ULA IPv6.
Loopback, link-local, public and temporary/secondary/deprecated/tentative/
inactive addresses are excluded, as are links that are not up. Eligible
addresses are grouped per interface, matched against approved interface and
subnet (or prefix) pairs, and resolved into an explicit decision: on a fresh
installation one eligible interface configures automatically, several wait
for an authenticated operator, and none keeps waiting with troubleshooting
guidance. An existing installation never repeats automatic selection, even
when its approvals list is empty or none of its approvals is present.
Console links are HTTPS on port 443 with bracketed IPv6 literals. No secret
is produced, no state is written and no listener is opened: the next slice
integrates this API.

The parser follows what `ip -j address` actually emits on the primary target
(Ubuntu 26.04, iproute2 6.x): an address's state is a set of top-level boolean
keys inside its `addr_info` entry (`"temporary": true`, `"tentative": true`,
`"dadfailed": true`, `"deprecated": true`) beside `preferred_life_time` and
`valid_life_time`, not a `flags` list. Both spellings are read, so a temporary
or DAD-failed address cannot slip through as usable, and an address whose
preferred or valid lifetime is zero (or not a positive integer) is refused. An
entry is also refused when its declared family does not match the literal
(`inet` with an IPv6 address, `inet6` with an IPv4 one), when the supernet the
address and prefixlen describe reaches outside RFC1918 or ULA, or when it is a
scoped literal rather than a global one (`scope: link`, `host`, `site` or
`admin-local`). A link counts as up only when its operstate is usable and its
interface flags carry `UP`. Empty `{}` entries inside `addr_info` are ignored
rather than treated as addresses or as malformed output.

Contract: DEC-NET-001 (usable IPv4 and IPv6 HTTPS links after installation
and at boot; the IPv6 switch governs IPv6 to the built-in listener),
DEC-NET-003 (approved interface and IPv4 subnet or IPv6 prefix pairs;
addresses update automatically within an approved pair; a new interface or a
new subnet stays pending until explicit approval), DEC-NET-007 (first-boot
selection with its three outcomes; existing installations retain their
approvals), M12_TICKETS.md 008 with §First-boot selection (no usable address
followed by delayed DHCP, one eligible dual-stack interface, IPv6 disabled,
multiple eligible interfaces) and §Proposed implementation safeguards
(exclude loopback, link-local and temporary addresses from normal console
links; keep public-facing interfaces closed). Approval expiry timing
(DEC-NET-008) and persistence are other slices.
"""
import ipaddress
import json
import subprocess

IP_COMMAND = ["ip", "-j", "address"]
IP_COMMAND_TIMEOUT = 10
HTTPS_PORT = 443

# `ip -j address` reports operstate "UNKNOWN" for links with no carrier
# concept (for example a VPN tunnel), which is usable; a literal "DOWN" or a
# missing state is not. The interface flags must also carry "UP": an operstate
# the driver still reports as "UP" on a link whose flags have no "UP" is not a
# route Books will serve.
USABLE_OPERSTATES = frozenset({"up", "unknown"})
USABLE_LINK_FLAGS = frozenset({"UP"})
# Every address flag iproute2 can report, in either spelling. Only these keys
# are read as flags, so a value such as "label" or "broadcast" never counts.
ADDRESS_FLAGS = frozenset({
    "primary", "secondary", "temporary", "tentative", "deprecated", "dadfailed",
    "failed", "inaccessible", "detached", "inactive", "interim", "suspended",
    "home", "nodad", "managed", "noprefixroute", "autojoin", "stable-privacy",
    "attached", "prefered",
})
UNUSABLE_ADDRESS_FLAGS = frozenset({
    "tentative", "failed", "inaccessible", "deprecated", "temporary",
    "secondary", "detached", "inactive", "interim", "dadfailed", "suspended",
})
# A usable console address is a global one. Link-local, host-scoped, site-local
# and admin-local literals are not routes Books advertises or binds.
USABLE_ADDRESS_SCOPES = frozenset({"global"})
LIFETIME_KEYS = ("preferred_life_time", "valid_life_time")
PRIVATE_V4 = tuple(ipaddress.ip_network(name) for name in
                   ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
ULA_V6 = ipaddress.ip_network("fc00::/7")

SELECTED_GUIDANCE = ("One eligible private interface was configured "
                     "automatically; HTTPS access is open on its addresses.")
APPROVED_GUIDANCE = ("Approved networks are present. Addresses updated within "
                     "the approved interface and subnet pairs; other routes stay closed.")
OPERATOR_GUIDANCE = ("Several private interfaces are eligible. Access stays closed "
                     "until an authenticated operator selects the intended interfaces "
                     "at the console.")
NO_ADDRESS_GUIDANCE = ("No usable private address is available yet. Access stays "
                       "closed; check the guest's network configuration or wait for "
                       "DHCP, and use the local console for recovery.")
AWAIT_APPROVAL_GUIDANCE = ("No approved network is present. Access stays closed; an "
                           "existing installation never repeats automatic selection. "
                           "Reapprove through the console.")


class NetworkDiscoveryError(Exception):
    """The address discovery could not be run or its output could not be parsed."""


class NetworkSelectionError(Exception):
    """The approvals or selection inputs are not valid."""


def _run_ip():
    return subprocess.run(list(IP_COMMAND), capture_output=True, text=True,
                          timeout=IP_COMMAND_TIMEOUT)


def discover(runner=None):
    """Run `ip -j address` and parse it. `runner` is injectable for tests."""
    runner = runner or _run_ip
    try:
        completed = runner()
    except FileNotFoundError as exc:
        raise NetworkDiscoveryError("`ip` is unavailable on this system") from exc
    except subprocess.TimeoutExpired as exc:
        raise NetworkDiscoveryError("`ip -j address` timed out") from exc
    if completed.returncode != 0:
        raise NetworkDiscoveryError(f"`ip -j address` failed (exit {completed.returncode}): "
                                    f"{(completed.stderr or '').strip()[:200]}")
    return parse_address_output(completed.stdout)


def parse_address_output(text):
    """Normalize `ip -j address` JSON into interface records; pure and injectable."""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise NetworkDiscoveryError(f"`ip -j address` output is not JSON: {exc}") from exc
    if not isinstance(data, list):
        raise NetworkDiscoveryError("`ip -j address` output is not a list of interfaces")
    interfaces = []
    for item in data:
        if not isinstance(item, dict):
            raise NetworkDiscoveryError("an interface entry is not an object")
        name = item.get("ifname")
        if not isinstance(name, str) or not name:
            raise NetworkDiscoveryError("an interface entry has no ifname")
        addr_info = item.get("addr_info") or []
        if not isinstance(addr_info, list):
            raise NetworkDiscoveryError(f"interface {name} has malformed addr_info")
        flags = item.get("flags")
        interfaces.append({
            "name": name,
            "operstate": item.get("operstate"),
            "flags": flags if isinstance(flags, list) else [],
            "addresses": [entry for entry in addr_info if isinstance(entry, dict) and entry],
        })
    return interfaces


def _private_scopes(version):
    return PRIVATE_V4 if version == 4 else (ULA_V6,)


def _usable_link(record):
    """(usable, reason) for one interface record."""
    if "LOOPBACK" in record["flags"] or record["name"] == "lo":
        return False, "loopback"
    flags = {str(flag).upper() for flag in record["flags"]}
    if not USABLE_LINK_FLAGS <= flags:
        return False, "link has no UP flag"
    operstate = (record["operstate"] or "").lower()
    if operstate not in USABLE_OPERSTATES:
        return False, f"link state {operstate or 'unknown'}"
    return True, ""


def _address_flags(entry):
    """The address flags of one addr_info entry, in either iproute2 spelling."""
    flags = set()
    listed = entry.get("flags")
    if isinstance(listed, list):
        flags |= {str(flag).lower() for flag in listed} & ADDRESS_FLAGS
    for name, value in entry.items():
        if value and name.lower() in ADDRESS_FLAGS:
            flags.add(name.lower())
    return flags


def _lifetimes_usable(entry):
    """An address iproute2 reports as expired, or no longer preferred, is not usable."""
    for name in LIFETIME_KEYS:
        if name not in entry:
            continue
        value = entry[name]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return False
    return True


def _usable_address(entry, ipv6_enabled):
    """A normalized {family, address, prefixlen, subnet} record, or None."""
    family = entry.get("family")
    if family not in ("inet", "inet6"):
        return None
    if family == "inet6" and not ipv6_enabled:
        return None
    text = entry.get("local") or entry.get("address")
    prefixlen = entry.get("prefixlen")
    if not isinstance(text, str) or not text:
        return None
    limit = 32 if family == "inet" else 128
    if isinstance(prefixlen, bool) or not isinstance(prefixlen, int) or not 0 < prefixlen <= limit:
        return None
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    # A `%zone` scope id names a kernel route, not a bindable or matchable address:
    # discovery carries plain literals only, so a scoped literal is never usable.
    if "%" in text or getattr(address, "scope_id", ""):
        return None
    # The literal must match the family the entry declares: `inet` never carries
    # an IPv6 address and `inet6` never carries an IPv4 one.
    if address.version != (4 if family == "inet" else 6):
        return None
    scope = entry.get("scope")
    if scope is not None and (not isinstance(scope, str) or scope.lower() not in USABLE_ADDRESS_SCOPES):
        return None
    if not any(address in private for private in _private_scopes(address.version)):
        return None
    if _address_flags(entry) & UNUSABLE_ADDRESS_FLAGS:
        return None
    if not _lifetimes_usable(entry):
        return None
    try:
        network = ipaddress.ip_network(f"{address}/{prefixlen}", strict=False)
    except ValueError:
        return None
    # The address alone being private is not enough: the interface's subnet must
    # stay inside the private range too, so a private host reported with a
    # supernet prefix (192.168.1.10/8) is not an approved private route.
    if not any(network.subnet_of(private) for private in _private_scopes(network.version)):
        return None
    return {"family": family, "address": str(address), "prefixlen": prefixlen,
            "subnet": str(network)}


def group_interfaces(interfaces, ipv6_enabled=True):
    """Group stable usable private addresses per interface and subnet."""
    groups, skipped = [], []
    for record in interfaces:
        usable, reason = _usable_link(record)
        if not usable:
            skipped.append({"name": record["name"], "reason": reason})
            continue
        subnets = {}
        for entry in record["addresses"]:
            address = _usable_address(entry, ipv6_enabled)
            if address is None:
                continue
            subnets.setdefault((address["family"], address["subnet"]), []).append(address["address"])
        if not subnets:
            skipped.append({"name": record["name"], "reason": "no usable private address"})
            continue
        grouped = [{"family": family, "subnet": subnet, "addresses": sorted(found)}
                   for (family, subnet), found in sorted(subnets.items())]
        groups.append({"name": record["name"], "subnets": grouped})
    return groups, skipped


def normalize_approvals(approvals):
    """Validate approved (interface, subnet) pairs into canonical dicts."""
    normalized = []
    for item in approvals or ():
        if isinstance(item, dict):
            name, subnet = item.get("interface"), item.get("subnet")
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            name, subnet = item
        else:
            raise NetworkSelectionError(f"approval {item!r} must be an (interface, subnet) pair")
        if not isinstance(name, str) or not name.strip():
            raise NetworkSelectionError(f"approval {item!r} has no interface name")
        try:
            network = ipaddress.ip_network(str(subnet), strict=True)
        except ValueError as exc:
            raise NetworkSelectionError(f"approval subnet {subnet!r} is not a canonical "
                                        f"network: {exc}") from exc
        if not any(network.subnet_of(scope) for scope in _private_scopes(network.version)):
            raise NetworkSelectionError(f"approval subnet {subnet!r} is not a private "
                                        "RFC1918 or ULA network")
        normalized.append({"interface": name.strip(), "subnet": str(network)})
    return normalized


def match_routes(groups, approvals):
    """Split discovered routes into approved, pending and unmatched approvals (DEC-NET-003).

    An address on an approved interface and subnet pair is approved even when
    the host address changed within the pair. A new interface or a new subnet
    on an approved interface is pending, never automatic.
    """
    approved_index = {(item["interface"], item["subnet"]) for item in approvals}
    approved, pending, matched = [], [], set()
    for group in groups:
        for entry in group["subnets"]:
            route = {"interface": group["name"], "family": entry["family"],
                     "subnet": entry["subnet"], "addresses": list(entry["addresses"])}
            key = (route["interface"], route["subnet"])
            if key in approved_index:
                approved.append(route)
                matched.add(key)
            else:
                pending.append(route)
    unmatched = [item for item in approvals if (item["interface"], item["subnet"]) not in matched]
    return approved, pending, unmatched


def decide_first_boot(groups):
    """The explicit DEC-NET-007 decision for a fresh installation."""
    if not groups:
        return {"kind": "no-address", "guidance": NO_ADDRESS_GUIDANCE, "candidates": []}
    if len(groups) == 1:
        return {"kind": "single", "interface": groups[0]["name"], "guidance": SELECTED_GUIDANCE,
                "candidates": [groups[0]["name"]]}
    return {"kind": "ambiguous", "guidance": OPERATOR_GUIDANCE,
            "candidates": sorted(group["name"] for group in groups)}


def https_links(routes, ipv6_enabled=True):
    """Console HTTPS links: port 443, IPv6 literals bracketed, IPv4 first."""
    ordered = []
    for route in routes:
        for text in route["addresses"]:
            address = ipaddress.ip_address(text)
            if address.version == 6 and not ipv6_enabled:
                continue
            ordered.append((address.version, int(address), str(address)))
    ordered.sort()
    links, seen = [], set()
    for version, _, text in ordered:
        host = f"[{text}]" if version == 6 else text
        link = f"https://{host}:{HTTPS_PORT}/"
        if link not in seen:
            seen.add(link)
            links.append(link)
    return links


def plan_from_interfaces(interfaces, approvals, *, first_boot, ipv6_enabled=True):
    """The pure decision layer over already-parsed interface records."""
    if not isinstance(first_boot, bool):
        raise NetworkSelectionError("first_boot must be given explicitly as True or False")
    approvals = normalize_approvals(approvals)
    groups, skipped = group_interfaces(interfaces, ipv6_enabled)
    if first_boot and approvals:
        raise NetworkSelectionError("a first-boot plan cannot carry existing approvals")
    approved, pending, unmatched = match_routes(groups, approvals)
    if first_boot:
        decision = decide_first_boot(groups)
        if decision["kind"] == "single":
            selected = [route for route in approved + pending if route["interface"] == decision["interface"]]
            pending = [route for route in pending if route["interface"] != decision["interface"]]
            approved = []
            links = https_links(selected, ipv6_enabled)
        else:
            selected = []
            approved, pending = [], []
            links = []
        kind = {"single": "auto-selected", "ambiguous": "operator-required",
                "no-address": "no-address"}[decision["kind"]]
        return {"kind": kind, "guidance": decision["guidance"], "selected": selected,
                "approved": approved, "pending": pending, "unmatched": unmatched,
                "candidates": decision["candidates"], "skipped": skipped, "links": links}
    # Existing installation: approvals decide, never automatic selection
    # (DEC-NET-007 and DEC-NET-003), including an empty approvals list.
    kind = "approved" if approved else "await-approval"
    return {"kind": kind, "guidance": APPROVED_GUIDANCE if approved else AWAIT_APPROVAL_GUIDANCE,
            "selected": [], "approved": approved, "pending": pending, "unmatched": unmatched,
            "candidates": [], "skipped": skipped,
            "links": https_links(approved, ipv6_enabled)}


def plan_network_selection(approvals, *, first_boot, ipv6_enabled=True, runner=None):
    """Discover live addresses and return the plan (see plan_from_interfaces)."""
    return plan_from_interfaces(discover(runner), approvals, first_boot=first_boot,
                                ipv6_enabled=ipv6_enabled)
