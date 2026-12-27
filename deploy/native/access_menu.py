"""DEC-NET-001, 012 and 013. Local authenticated operator menu only."""
import http.client
import json
from pathlib import Path
import ssl

import installation
import network_boot
import service_boot


def prove_ipv4(profile, runtime, ca, prompt):
    listener, _ = installation.load_listener(runtime, profile["installation_id"], profile["ipv6"])
    if not listener:
        return False
    context = ssl.create_default_context(cafile=str(ca / "ca.pem"))
    for address in listener["addresses"]:
        if ":" in address:
            continue
        conn = http.client.HTTPSConnection(address, timeout=4, context=context)
        try:
            conn.request("GET", "/accounts/login/")
            if conn.getresponse().status == 200:
                return prompt(f"Open https://{address}/ on your device. Type the working IPv4 address: ").strip() == address
        except (OSError, http.client.HTTPException):
            continue
        finally:
            conn.close()
    return False


def expert(path, profile, prompt):
    flag = path.with_name(installation.HTTP_FILE)
    if flag.exists() or flag.is_symlink():
        if prompt("Remove expert HTTP configuration and restore HTTPS? [y/N] ").lower() != "y":
            return False
        flag.unlink()
        return True
    if profile["mode"] != "builtin" or not profile["installation_id"]:
        raise ValueError("Use built-in HTTPS and finish pairing first.")
    print("WARNING. HTTP exposes passwords, sessions and financial records to anyone on the path.")
    print("Use only on an isolated private network. Pairing and browser network changes are disabled.")
    print("To enable, type exactly", installation.HTTP_ACK)
    if prompt("Risk acknowledgement: ") != installation.HTTP_ACK:
        return False
    network_boot._atomic_write(flag, json.dumps(dict(installation_id=profile["installation_id"],
                                                      acknowledgement=installation.HTTP_ACK)), 0o644)
    return True


def menu(*, path=Path(service_boot.PROFILE), control=Path(service_boot.CONTROL_DIR),
         runtime=Path(service_boot.RUNTIME_DIR), ca=Path(service_boot.CA_DIR), prompt=input):
    import access_profile
    import books_admin
    profile = installation.load_profile(path)
    print("Installation access", profile["mode"], profile["host"] or "IP addresses",
          "trusted proxy", profile["proxy"] or "none")
    print("1 Built-in HTTPS and DNS name   2 Existing HTTPS proxy   3 IPv6   4 Expert HTTP")
    pick = prompt("Choose a number or press Enter to exit: ").strip()
    if not pick:
        return
    if not profile["installation_id"] or not profile["bootstrap"]:
        raise ValueError("Missing installation identity. Keep the existing access configuration.")
    if not control.exists():
        if profile["mode"] != "proxy" or ca.exists():
            raise ValueError("Missing network history. Review recovery before switching.")
        control.mkdir(mode=0o700)
    with books_admin.locked(control):
        if profile != installation.load_profile(path):
            raise ValueError("Profile changed. Review current settings.")
        if pick == "4":
            if not expert(path, profile, prompt):
                print("No change.")
                return
        else:
            if installation.expert_http(path, profile):
                raise ValueError("Restore HTTPS in the menu and restart before changing other settings.")
            mode, host, proxy, ipv6 = (profile[k] for k in ("mode", "host", "proxy", "ipv6"))
            if pick == "1":
                mode, proxy = "builtin", ""
                host = prompt("Private DNS name or Enter for IP only: ").strip().lower()
                if profile["mode"] == "proxy":
                    ipv6 = True
                    print("Check guest firewall rules and remove the old proxy route.")
            elif pick == "2":
                mode = "proxy"
                host = prompt("Private DNS name at the HTTPS proxy: ").strip().lower()
                proxy = prompt("Trusted proxy IPv4 address: ").strip()
                print("Restrict port 8080 to this proxy at the guest firewall. Manage IPv6 at the proxy.")
            elif pick == "3" and mode == "builtin":
                ipv6 = not ipv6
            else:
                raise ValueError("Choose 1–4. In proxy mode manage IPv6 at the proxy.")
            print("Proposed", mode, repr(host), repr(proxy), "IPv6", ipv6 if mode == "builtin" else "at proxy")
            if prompt("Save and restart Books now? [y/N] ").lower() != "y":
                return
            if mode == "builtin" and profile["mode"] == "proxy":
                ident = profile["installation_id"]
                if not network_boot._read_record(control, ident):
                    if ca.exists() or network_boot._read_fresh(control) not in ("", ident):
                        raise ValueError("Review the existing authority and network history first.")
                    if prompt("First built-in start may select one private interface. Type FIRST to allow: ") != "FIRST":
                        return
                    network_boot._atomic_write(control / network_boot.FRESH_FILE, ident, 0o600)
            access_profile.change(path, mode=mode, host=host, proxy=proxy, ipv6=ipv6,
                                   check_ipv4=lambda: prove_ipv4(profile, runtime, ca, prompt))
    print("Access saved. Check the service journal and verify login. Use this menu again for recovery.")
    import subprocess
    subprocess.run(["/usr/bin/systemctl", "restart", "books.service"], check=True, timeout=120)
