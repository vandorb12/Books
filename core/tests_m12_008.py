"""M12-008 network selection: first-boot discovery and approval matching primitives.

Synthetic recorded `ip -j address` payloads only. Nothing here runs `ip`, opens a
socket, reads a host interface, writes state or touches a book: discovery is
exercised through injected runners, including failure runners, and every decision
is made in memory. No secret is produced or printed, and no listener exists yet;
this module verifies the pure API the next slice will integrate (M12_TICKETS.md
008 boundary: "no state writes or listener yet" for this ticket's selection layer).

Contract: DEC-NET-001 (usable IPv4/IPv6 HTTPS links, bracketed IPv6 literals, the
IPv6 switch), DEC-NET-003 (approved interface+subnet pairs update addresses
automatically; a new interface or new subnet stays pending; other approved routes
keep working), DEC-NET-007 (fresh install: one eligible interface configures
automatically, several wait for the operator, none keeps waiting with guidance; an
existing installation never repeats automatic selection, even with empty or absent
approvals), M12_TICKETS.md 008 acceptance (IPv4-only, IPv6-only and dual-stack
guests; never print pairing secrets) and §First-boot selection (delayed DHCP, one
eligible dual-stack interface, IPv6 disabled, multiple eligible interfaces), and
§Proposed implementation safeguards (exclude loopback, link-local and temporary
addresses; keep public-facing interfaces closed). UbuntuProbeTests records the
December 2026 Ubuntu 26.04 probe: iproute2 reports address state as top-level
boolean keys beside the lifetime fields, and each of those forms was wrongly
accepted by the first draft of the filter. Expiry timing (DEC-NET-008),
persistence and the listener are other slices.
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "deploy" / "native"
if str(NATIVE) not in sys.path:
    sys.path.append(str(NATIVE))  # appended, so the repository packages win

import network_selection as netsel  # noqa: E402


def addr(family, local, prefixlen, **extra):
    entry = {"family": family, "local": local, "prefixlen": prefixlen}
    entry.update(extra)
    return entry


def iface(name, operstate="UP", flags=("BROADCAST", "MULTICAST", "UP", "LOWER_UP"), addresses=()):
    return {"ifname": name, "link_index": 2, "mtu": 1500, "operstate": operstate,
            "flags": list(flags), "addr_info": list(addresses)}


def payload(*interfaces):
    return json.dumps(list(interfaces))


def completed(text, returncode=0, stderr=""):
    return subprocess.CompletedProcess(netsel.IP_COMMAND, returncode, text, stderr)


def runner_for(text, returncode=0, stderr=""):
    return lambda: completed(text, returncode, stderr)


LO = iface("lo", "UNKNOWN", ("LOOPBACK", "UP", "LOWER_UP"),
           [addr("inet", "127.0.0.1", 8), addr("inet6", "::1", 128)])
ETH0_DUAL = iface("eth0", "UP", addresses=[
    addr("inet", "192.168.1.10", 24, broadcast="192.168.1.255"),
    addr("inet6", "fe80::1234:abcd", 64, scope="link", flags=["noprefixroute"]),
    addr("inet6", "fd00::1234", 64),
])
WLAN1 = iface("wlan1", "UP", addresses=[addr("inet", "10.0.0.5", 24)])


def plan(text, approvals=(), first_boot=True, ipv6_enabled=True):
    return netsel.plan_network_selection(approvals, first_boot=first_boot,
                                         ipv6_enabled=ipv6_enabled,
                                         runner=runner_for(payload(text) if not isinstance(text, str)
                                                          else text))


def grouped(*interfaces, ipv6_enabled=True):
    parsed = netsel.parse_address_output(payload(*interfaces))
    return netsel.group_interfaces(parsed, ipv6_enabled)


class DiscoveryTests(unittest.TestCase):
    def test_realistic_payload_parses(self):
        interfaces = netsel.discover(runner_for(payload(LO, ETH0_DUAL)))
        self.assertEqual([item["name"] for item in interfaces], ["lo", "eth0"])
        self.assertEqual(interfaces[1]["operstate"], "UP")

    def test_malformed_json_raises(self):
        with self.assertRaises(netsel.NetworkDiscoveryError):
            netsel.parse_address_output("not json {")

    def test_non_list_and_missing_ifname_raise(self):
        with self.assertRaises(netsel.NetworkDiscoveryError):
            netsel.parse_address_output('{"ifname": "eth0"}')
        with self.assertRaises(netsel.NetworkDiscoveryError):
            netsel.parse_address_output('[{"operstate": "UP"}]')

    def test_runner_absent_timeout_and_failure_raise(self):
        def missing():
            raise FileNotFoundError("ip")
        with self.assertRaises(netsel.NetworkDiscoveryError):
            netsel.discover(missing)

        def timeout():
            raise subprocess.TimeoutExpired(netsel.IP_COMMAND, netsel.IP_COMMAND_TIMEOUT)
        with self.assertRaises(netsel.NetworkDiscoveryError):
            netsel.discover(timeout)
        with self.assertRaises(netsel.NetworkDiscoveryError) as caught:
            netsel.discover(runner_for("", returncode=1, stderr="RTNETLINK answers: Cannot allocate memory"))
        self.assertIn("RTNETLINK", str(caught.exception))


class AddressFilterTests(unittest.TestCase):
    def groups(self, *interfaces, ipv6_enabled=True):
        return grouped(*interfaces, ipv6_enabled=ipv6_enabled)

    def test_loopback_link_and_addresses_excluded(self):
        groups, skipped = self.groups(LO)
        self.assertEqual(groups, [])
        self.assertEqual(skipped[0]["reason"], "loopback")
        # A loopback address on a normal interface is still not usable.
        groups, skipped = self.groups(iface("eth0", addresses=[addr("inet", "127.0.0.1", 8)]))
        self.assertEqual(groups, [])
        self.assertEqual(skipped[0]["reason"], "no usable private address")

    def test_link_local_public_and_apiipa_excluded(self):
        groups, _ = self.groups(iface("eth0", addresses=[
            addr("inet", "169.254.9.9", 16),
            addr("inet", "8.8.8.8", 24),
            addr("inet6", "fe80::5", 64, scope="link"),
            addr("inet6", "2001:db8::5", 64),
        ]))
        self.assertEqual(groups, [])

    def test_rfc1918_and_ula_boundaries_usable(self):
        groups, _ = self.groups(iface("eth0", addresses=[
            addr("inet", "10.255.0.1", 24),
            addr("inet", "172.16.0.1", 24),
            addr("inet", "172.20.5.5", 20),
            addr("inet", "192.168.4.4", 24),
            addr("inet6", "fc00::1", 64),
            addr("inet6", "fdff::9", 64),
        ]))
        self.assertEqual(len(groups[0]["subnets"]), 6)
        # 172.32.0.0 is outside 172.16.0.0/12; fe80 and ff00 are outside fc00::/7.
        groups, _ = self.groups(iface("eth1", addresses=[addr("inet", "172.32.0.1", 24)]))
        self.assertEqual(groups, [])

    def test_unstable_address_flags_excluded(self):
        groups, _ = self.groups(iface("eth0", addresses=[
            addr("inet6", "fd00::1", 64, flags=["temporary"]),
            addr("inet6", "fd00::2", 64, flags=["deprecated"]),
            addr("inet6", "fd00::3", 64, flags=["tentative"]),
            addr("inet", "192.168.1.2", 24, flags=["secondary"]),
            addr("inet", "192.168.1.3", 24, flags=["inactive"]),
        ]))
        self.assertEqual(groups, [])

    def test_down_and_addressless_links_excluded(self):
        parsed = netsel.parse_address_output(payload(
            iface("eth0", "DOWN", addresses=[addr("inet", "192.168.1.10", 24)]),
            iface("eth1", "UP"),
        ))
        groups, skipped = netsel.group_interfaces(parsed)
        self.assertEqual(groups, [])
        self.assertEqual({item["reason"] for item in skipped},
                         {"link state down", "no usable private address"})

    def test_malformed_address_entries_skipped(self):
        groups, _ = self.groups(iface("eth0", addresses=[
            addr("inet", "not-an-ip", 24),
            addr("inet", "192.168.1.10", "24"),
            addr("inet", "192.168.1.11", 0),
            addr("inet", "192.168.1.12", 33),
            addr("inet6", "fd00::7", 129),
            {"family": "inet", "prefixlen": 24},
            addr("inet", "192.168.1.13", 24),
        ]))
        self.assertEqual(groups[0]["subnets"][0]["addresses"], ["192.168.1.13"])

    def test_tunnel_operstate_unknown_is_usable(self):
        groups, _ = self.groups(iface("tun0", "UNKNOWN", ("POINTOPOINT", "NOARP", "UP"),
                                      [addr("inet", "10.8.0.2", 24)]))
        self.assertEqual(groups[0]["name"], "tun0")


class UbuntuProbeTests(unittest.TestCase):
    """What the December 2026 Ubuntu 26.04 guest's `ip -j address` actually showed:
    address state as top-level boolean keys beside `preferred_life_time`, not a
    `flags` list. Each case here was accepted by the first draft of the filter and
    is refused now, while the older `flags` spelling still works."""

    def groups(self, *interfaces, ipv6_enabled=True):
        return grouped(*interfaces, ipv6_enabled=ipv6_enabled)

    def test_top_level_address_flags_excluded(self):
        groups, _ = self.groups(iface("eth0", addresses=[
            addr("inet6", "fd00::1", 64, temporary=True),
            addr("inet6", "fd00::2", 64, tentative=True),
            addr("inet6", "fd00::3", 64, dadfailed=True),
            addr("inet6", "fd00::4", 64, deprecated=True),
            addr("inet", "192.168.1.2", 24, secondary=True),
            addr("inet", "192.168.1.3", 24, detached=True),
        ]))
        self.assertEqual(groups, [])
        # A stable address carries its state the same way and is still usable.
        groups, _ = self.groups(iface("eth0", addresses=[
            addr("inet6", "fd00::5", 64, primary=True, noprefixroute=False)]))
        self.assertEqual(groups[0]["subnets"][0]["addresses"], ["fd00::5"])

    def test_invalid_lifetimes_excluded(self):
        groups, _ = self.groups(iface("eth0", addresses=[
            addr("inet6", "fd00::1", 64, preferred_life_time=0, valid_life_time=4294967295),
            addr("inet6", "fd00::2", 64, valid_life_time=0),
            addr("inet6", "fd00::3", 64, preferred_life_time=-1),
            addr("inet", "192.168.1.3", 24, preferred_life_time="forever"),
            addr("inet", "192.168.1.4", 24, preferred_life_time=True),
        ]))
        self.assertEqual(groups, [])
        groups, _ = self.groups(iface("eth1", addresses=[
            addr("inet6", "fd00::9", 64, preferred_life_time=30, valid_life_time=60)]))
        self.assertEqual(groups[0]["subnets"][0]["addresses"], ["fd00::9"])

    def test_family_and_literal_mismatch_excluded(self):
        groups, _ = self.groups(iface("eth0", addresses=[
            addr("inet", "fd00::1", 24),      # an IPv6 literal declared as inet
            addr("inet6", "192.168.1.10", 24),  # an IPv4 literal declared as inet6
        ]))
        self.assertEqual(groups, [])

    def test_non_private_supernet_excluded(self):
        groups, _ = self.groups(iface("eth0", addresses=[
            addr("inet", "192.168.1.10", 8),   # 192.168.0.0/8 reaches outside RFC1918
            addr("inet", "172.20.5.5", 11),    # 172.0.0.0/11 is not RFC1918
            addr("inet6", "fd00::1", 6),       # fc00::/6 reaches outside fc00::/7
        ]))
        self.assertEqual(groups, [])
        groups, _ = self.groups(iface("eth1", addresses=[
            addr("inet", "10.0.0.5", 8),
            addr("inet", "172.20.5.5", 12),
            addr("inet6", "fd00::1", 8),
        ]))
        self.assertEqual([entry["subnet"] for entry in groups[0]["subnets"]],
                         ["10.0.0.0/8", "172.16.0.0/12", "fd00::/8"])

    def test_scoped_literals_excluded(self):
        groups, _ = self.groups(iface("eth0", addresses=[
            addr("inet6", "fec0::5", 64, scope="site"),        # site-local inside fc00::/7
            addr("inet6", "fd00::6", 64, scope="admin-local"),
            addr("inet6", "fd00::7", 64, scope="link"),
            addr("inet", "192.168.1.8", 24, scope="host"),
            addr("inet", "192.168.1.9", 24, scope=""),
        ]))
        self.assertEqual(groups, [])
        groups, _ = self.groups(iface("eth1", addresses=[
            addr("inet", "192.168.1.10", 24, scope="global"),
            addr("inet6", "fd00::10", 64, scope="global")]))
        self.assertEqual(len(groups[0]["subnets"]), 2)

    def test_zone_scoped_ipv6_literals_excluded(self):
        """A `%zone` scope id names a kernel route, not a bindable or matchable address:
        discovery never carries a scoped literal, and one never becomes a link."""
        groups, _ = self.groups(iface("eth0", addresses=[
            addr("inet6", "fd00::1234%eth0", 64),    # scoped ULA literal
            addr("inet6", "fd00::1234%25eth0", 64),  # percent-escaped form
            addr("inet6", "fe80::1%eth0", 64, scope="link"),
            addr("inet", "192.168.1.10%eth0", 24),   # a scope id is never valid on inet
        ]))
        self.assertEqual(groups, [])
        groups, _ = self.groups(iface("eth1", addresses=[
            addr("inet", "192.168.1.10", 24), addr("inet6", "fd00::1234", 64)]))
        self.assertEqual([entry["subnet"] for entry in groups[0]["subnets"]],
                         ["192.168.1.0/24", "fd00::/64"])

    def test_down_link_lacking_up_flag_excluded(self):
        groups, skipped = self.groups(iface("eth0", "UP", ("BROADCAST", "MULTICAST", "LOWER_UP"),
                                            [addr("inet", "192.168.1.10", 24)]))
        self.assertEqual(groups, [])
        self.assertEqual(skipped[0]["reason"], "link has no UP flag")

    def test_empty_addr_info_entries_ignored(self):
        interfaces = netsel.parse_address_output(payload(
            iface("eth0", addresses=[{}, None, addr("inet", "192.168.1.10", 24)])))
        self.assertEqual(interfaces[0]["addresses"], [addr("inet", "192.168.1.10", 24)])
        groups, _ = netsel.group_interfaces(interfaces)
        self.assertEqual(groups[0]["subnets"][0]["addresses"], ["192.168.1.10"])

    def test_probe_payload_groups_only_the_stable_addresses(self):
        interfaces = netsel.parse_address_output(payload(
            iface("lo", "UNKNOWN", ("LOOPBACK", "UP", "LOWER_UP"),
                  [addr("inet", "127.0.0.1", 8, scope="host"),
                   addr("inet6", "::1", 128, scope="host")]),
            iface("eth0", "UP", addresses=[
                addr("inet", "192.168.1.10", 24, broadcast="192.168.1.255", scope="global",
                     valid_life_time=4294967295, preferred_life_time=4294967295),
                addr("inet6", "fe80::1234:abcd", 64, scope="link", noprefixroute=True),
                addr("inet6", "fd00::1234", 64, scope="global", primary=True,
                     valid_life_time=4294967295, preferred_life_time=4294967295),
                addr("inet6", "fd00::c0ffee", 64, scope="global", temporary=True,
                     valid_life_time=60, preferred_life_time=30),
                addr("inet6", "fd00::beef", 64, scope="global", tentative=True,
                     valid_life_time=4294967295, preferred_life_time=4294967295),
            ])))
        groups, skipped = netsel.group_interfaces(interfaces)
        self.assertEqual([group["name"] for group in groups], ["eth0"])
        self.assertEqual([(entry["subnet"], entry["addresses"]) for entry in groups[0]["subnets"]],
                         [("192.168.1.0/24", ["192.168.1.10"]), ("fd00::/64", ["fd00::1234"])])
        result = netsel.plan_from_interfaces(interfaces, (), first_boot=True)
        self.assertEqual(result["links"], ["https://192.168.1.10:443/", "https://[fd00::1234]:443/"])


class GroupingAndSwitchTests(unittest.TestCase):
    def test_dual_stack_grouped_per_interface_and_subnet(self):
        parsed = netsel.parse_address_output(payload(LO, ETH0_DUAL, WLAN1))
        groups, skipped = netsel.group_interfaces(parsed)
        self.assertEqual([group["name"] for group in groups], ["eth0", "wlan1"])
        self.assertEqual(skipped[0]["name"], "lo")
        subnets = groups[0]["subnets"]
        self.assertEqual([(entry["family"], entry["subnet"]) for entry in subnets],
                         [("inet", "192.168.1.0/24"), ("inet6", "fd00::/64")])
        # Two hosts on one subnet merge into one route.
        parsed = netsel.parse_address_output(payload(iface("eth0", addresses=[
            addr("inet", "192.168.1.10", 24), addr("inet", "192.168.1.11", 24)])))
        groups, _ = netsel.group_interfaces(parsed)
        self.assertEqual(groups[0]["subnets"][0]["addresses"], ["192.168.1.10", "192.168.1.11"])

    def test_ipv6_switch_off_omits_ipv6(self):
        # IPv6-only guest with the switch off: no eligible interface.
        only_v6 = iface("eth0", addresses=[addr("inet6", "fd00::1234", 64)])
        groups, _ = grouped(only_v6, ipv6_enabled=True)
        self.assertEqual(len(groups), 1)
        groups, skipped = grouped(only_v6, ipv6_enabled=False)
        self.assertEqual(groups, [])
        self.assertEqual(skipped[0]["reason"], "no usable private address")
        # Dual-stack guest with the switch off keeps only the IPv4 route.
        result = plan(payload(LO, ETH0_DUAL), ipv6_enabled=False)
        self.assertEqual(result["kind"], "auto-selected")
        self.assertEqual(result["links"], ["https://192.168.1.10:443/"])


class FirstBootDecisionTests(unittest.TestCase):
    def test_one_eligible_dual_stack_interface_auto_selects(self):
        result = plan(payload(LO, ETH0_DUAL))
        self.assertEqual(result["kind"], "auto-selected")
        self.assertEqual([route["interface"] for route in result["selected"]], ["eth0", "eth0"])
        self.assertEqual(result["pending"], [])
        self.assertEqual(result["links"], ["https://192.168.1.10:443/", "https://[fd00::1234]:443/"])

    def test_ipv4_only_and_ipv6_only_guests(self):
        result = plan(payload(LO, iface("eth0", addresses=[addr("inet", "10.0.0.5", 24)])))
        self.assertEqual(result["links"], ["https://10.0.0.5:443/"])
        result = plan(payload(LO, iface("eth0", addresses=[addr("inet6", "fd00::5", 64)])))
        self.assertEqual(result["links"], ["https://[fd00::5]:443/"])

    def test_multiple_eligible_interfaces_wait_for_operator(self):
        result = plan(payload(LO, ETH0_DUAL, WLAN1))
        self.assertEqual(result["kind"], "operator-required")
        self.assertEqual(result["candidates"], ["eth0", "wlan1"])
        self.assertEqual(result["links"], [])
        self.assertIn("operator", result["guidance"])

    def test_no_usable_address_keeps_waiting_with_guidance(self):
        # Delayed DHCP: only loopback and link-local exist at boot.
        result = plan(payload(LO, iface("eth0", addresses=[
            addr("inet", "169.254.1.1", 16), addr("inet6", "fe80::1", 64, scope="link")])))
        self.assertEqual(result["kind"], "no-address")
        self.assertIn("DHCP", result["guidance"])
        self.assertEqual(result["links"], [])
        # The same guest later gains a lease: a fresh plan auto-selects it.
        result = plan(payload(LO, iface("eth0", addresses=[addr("inet", "192.168.1.10", 24)])))
        self.assertEqual(result["kind"], "auto-selected")

    def test_first_boot_with_existing_approvals_rejected(self):
        with self.assertRaises(netsel.NetworkSelectionError):
            plan(payload(ETH0_DUAL), approvals=[("eth0", "192.168.1.0/24")], first_boot=True)

    def test_first_boot_flag_must_be_explicit(self):
        parsed = netsel.parse_address_output(payload(ETH0_DUAL))
        with self.assertRaises(netsel.NetworkSelectionError):
            netsel.plan_from_interfaces(parsed, (), first_boot=None)


class ApprovalMatchingTests(unittest.TestCase):
    def test_changed_lease_within_approved_pair_updates_automatically(self):
        result = plan(payload(LO, iface("eth0", addresses=[addr("inet", "192.168.1.42", 24)])),
                      approvals=[("eth0", "192.168.1.0/24")], first_boot=False)
        self.assertEqual(result["kind"], "approved")
        self.assertEqual(result["pending"], [])
        self.assertEqual(result["unmatched"], [])
        self.assertEqual(result["links"], ["https://192.168.1.42:443/"])

    def test_new_interface_on_known_subnet_stays_pending(self):
        vpn = iface("tun0", "UNKNOWN", ("POINTOPOINT", "NOARP", "UP"),
                    [addr("inet", "192.168.1.99", 24)])
        result = plan(payload(ETH0_DUAL, vpn),
                      approvals=[("eth0", "192.168.1.0/24")], first_boot=False)
        self.assertEqual(result["kind"], "approved")
        self.assertEqual([(route["interface"], route["subnet"]) for route in result["approved"]],
                         [("eth0", "192.168.1.0/24")])
        self.assertEqual([(route["interface"], route["subnet"]) for route in result["pending"]],
                         [("eth0", "fd00::/64"), ("tun0", "192.168.1.0/24")])
        self.assertEqual(result["links"], ["https://192.168.1.10:443/"])  # IPv6 not approved yet

    def test_new_subnet_on_approved_interface_stays_pending(self):
        result = plan(payload(iface("eth0", addresses=[
            addr("inet", "192.168.1.10", 24), addr("inet", "10.9.0.4", 24)])),
            approvals=[("eth0", "192.168.1.0/24")], first_boot=False)
        self.assertEqual([route["subnet"] for route in result["approved"]], ["192.168.1.0/24"])
        self.assertEqual([(route["subnet"], route["addresses"]) for route in result["pending"]],
                         [("10.9.0.0/24", ["10.9.0.4"])])

    def test_absent_approval_is_unmatched_and_other_routes_keep_working(self):
        old = ("eth1", "172.16.0.0/24")
        result = plan(payload(ETH0_DUAL), approvals=[old, ("eth0", "192.168.1.0/24")],
                      first_boot=False)
        self.assertEqual(result["unmatched"], [{"interface": "eth1", "subnet": "172.16.0.0/24"}])
        self.assertEqual(result["kind"], "approved")
        self.assertEqual(result["links"], ["https://192.168.1.10:443/"])

    def test_existing_installation_never_reselects(self):
        # Approvals exist but none is present: stay closed, do not auto-pick the one
        # eligible interface (DEC-NET-007 "never repeats automatic selection").
        result = plan(payload(ETH0_DUAL), approvals=[("eth9", "10.5.0.0/24")], first_boot=False)
        self.assertEqual(result["kind"], "await-approval")
        self.assertEqual(result["selected"], [])
        self.assertEqual(result["links"], [])
        self.assertEqual(result["unmatched"], [{"interface": "eth9", "subnet": "10.5.0.0/24"}])
        # Empty existing approvals (a preserved-but-empty list) also never reselects.
        result = plan(payload(ETH0_DUAL), approvals=[], first_boot=False)
        self.assertEqual(result["kind"], "await-approval")
        self.assertEqual(result["links"], [])
        self.assertEqual(len(result["pending"]), 2)

    def test_ipv6_approval_inactive_when_switch_off(self):
        result = plan(payload(ETH0_DUAL),
                      approvals=[("eth0", "192.168.1.0/24"), ("eth0", "fd00::/64")],
                      first_boot=False, ipv6_enabled=False)
        self.assertEqual(result["kind"], "approved")
        self.assertEqual(result["unmatched"], [{"interface": "eth0", "subnet": "fd00::/64"}])
        self.assertEqual(result["links"], ["https://192.168.1.10:443/"])

    def test_invalid_approvals_rejected(self):
        parsed = netsel.parse_address_output(payload(ETH0_DUAL))
        for bad in [("eth0", "192.168.1.10/24"),          # not a canonical network
                    ("eth0", "8.8.8.0/24"),               # not private
                    ("eth0", "172.16.0.0/8"),             # not fully inside RFC1918
                    ("", "192.168.1.0/24"),               # no interface name
                    ("eth0", "fd00::1/64"),               # not a canonical prefix
                    "eth0"]:                              # not a pair
            with self.assertRaises(netsel.NetworkSelectionError):
                netsel.plan_from_interfaces(parsed, [bad], first_boot=False)


class HttpsLinkTests(unittest.TestCase):
    def routes(self, *routes):
        return list(routes)

    def test_links_use_443_and_bracket_ipv6(self):
        links = netsel.https_links(self.routes(
            {"interface": "eth0", "family": "inet6", "subnet": "fd00::/64",
             "addresses": ["fd00::1234"]},
            {"interface": "eth0", "family": "inet", "subnet": "192.168.1.0/24",
             "addresses": ["192.168.1.10"]},
        ))
        self.assertEqual(links, ["https://192.168.1.10:443/", "https://[fd00::1234]:443/"])

    def test_links_sorted_deduplicated_and_switch_respecting(self):
        links = netsel.https_links(self.routes(
            {"interface": "eth0", "family": "inet", "subnet": "10.0.0.0/24",
             "addresses": ["10.0.0.9", "10.0.0.2", "10.0.0.9"]},
        ))
        self.assertEqual(links, ["https://10.0.0.2:443/", "https://10.0.0.9:443/"])
        links = netsel.https_links(self.routes(
            {"interface": "eth0", "family": "inet6", "subnet": "fd00::/64",
             "addresses": ["fd00::1"]},
        ), ipv6_enabled=False)
        self.assertEqual(links, [])

    def test_plan_never_emits_secrets(self):
        # Links carry only addresses and the fixed port; nothing else is in the plan.
        result = plan(payload(LO, ETH0_DUAL))
        self.assertTrue(all(link.startswith("https://") for link in result["links"]))
        blob = json.dumps(result)
        for word in ("key", "secret", "token", "passphrase", "fingerprint"):
            self.assertNotIn(word, blob.lower())


if __name__ == "__main__":
    unittest.main()
