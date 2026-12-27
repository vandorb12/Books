"""DEC-NET-003 through 009. Only the console and local socket unit call this code."""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import sys
from datetime import datetime, timedelta, timezone

APP = Path(__file__).resolve().parent
sys.path[:0] = [str(APP), str(APP / "vendor")]
import books_admin
import installation
import network_boot as boot
import network_events
import network_selection as selection
import service_boot

PAIRS = ("approve", "deny", "revoke", "reconsider")
CHOICES = {"policy": ("personal", "managed"), "web": ("on", "off"),
           "absence": tuple(map(str, boot.ABSENCE_DAYS))}


def _connection(plan, request):
    """Require a local address and a client on the same approved private route."""
    peer = ipaddress.ip_address(request["peer"])
    local = ipaddress.ip_address(request["local"].strip("[]"))
    if peer.is_loopback or peer.is_unspecified or peer.is_multicast:
        return False
    return any(str(local) in route["addresses"] and peer in ipaddress.ip_network(route["subnet"])
               for route in plan["approved"])


def _snapshot(profile, record, plan, active):
    policy = profile["policy"]
    admin = record.get("administration") or dict(policy=policy, web=policy == "personal",
                                                  revision=0, denied=[])
    approved = selection.normalize_approvals(active)
    pending = [p for p in selection.normalize_approvals(plan["pending"]) if p not in admin["denied"]]
    view = dict(admin, approved=approved, pending=pending, absence=record["absence_days"])
    content = json.dumps([profile["installation_id"], record["ca_sha256"], view,
                          plan["links"]], sort_keys=True).encode()
    view["revision"] = hashlib.sha256(content).hexdigest()
    present = selection.normalize_approvals(plan["approved"])
    view["missing"] = [dict(pair, last_seen=item["last_seen"].isoformat(),
                            expires=(item["last_seen"] + timedelta(days=view["absence"])).isoformat())
                       for item, pair in zip(active, approved) if pair not in present]
    return view, admin


def _change(request, view, admin, record, now):
    action = request["action"]
    if request.get("revision") != view["revision"]:
        raise ValueError("Networks or permissions changed. Review the current list.")
    if action in PAIRS:
        pair = {field: request.get(field) for field in ("interface", "subnet")}
        expected = {"approve": "pending", "deny": "pending", "revoke": "approved",
                    "reconsider": "denied"}[action]
        if pair not in view[expected]:
            raise ValueError("This network is no longer eligible for that decision.")
        if action == "approve":
            record["approvals"].append(dict(pair, last_seen=now))
            record["selection"] = ""
        elif action == "deny":
            admin["denied"].append(pair)
        elif action == "reconsider":
            admin["denied"].remove(pair)
        else:
            item = record["approvals"].pop(view["approved"].index(pair))
            record["history"].append(dict(item, ended=now, reason="revoked"))
            admin["denied"].append(pair)
    elif action in CHOICES and request.get("value") in CHOICES[action]:
        value = request["value"]
        if action == "policy":
            if admin["policy"] == value:
                raise ValueError("Policy already selected. Use the separate web grant control.")
            admin.update(policy=value, web=value == "personal")
        elif action == "web":
            admin["web"] = value == "on"
        else:
            record["absence_days"] = int(value)
    elif action == "review-restore" and request.get("value") == "ISOLATED":
        record["history"].extend(dict(i, ended=now, reason="revoked") for i in record["approvals"])
        record["approvals"] = []
        admin["web"] = False
    else:
        raise ValueError("Unknown network decision or value.")
    admin["revision"] += 1
    record["administration"] = admin


def decide(request, *, web=False, profile_path=service_boot.PROFILE,
           control=Path(service_boot.CONTROL_DIR), runtime=Path(service_boot.RUNTIME_DIR),
           runner=None, now=None):
    action = request.get("action")
    if web and action not in ("status", "approve", "deny"):
        raise ValueError("Operator-only action")
    with books_admin.locked(control):
        profile = installation.load_profile(profile_path)
        ident = profile["installation_id"]
        if profile["mode"] != "builtin" or not ident:
            raise ValueError("Built-in private HTTPS is required.")
        record = boot._read_record(control, ident)
        if not record or boot._read_fresh(control):
            raise ValueError("Complete first-boot network selection on the console first.")
        now = boot._aware(now or datetime.now(timezone.utc))
        active, expired = boot._apply_expiry(record, set(), now)
        plan = selection.plan_network_selection(active, first_boot=False,
                                               ipv6_enabled=profile["ipv6"], runner=runner)
        view, admin = _snapshot(profile, record, plan, active)
        if web:
            expected = {"action", "peer", "local"}
            if action != "status":
                expected.update(("interface", "subnet", "revision"))
            listener, _ = installation.load_listener(runtime, ident, profile["ipv6"])
            if (set(request) != expected or not listener or not _connection(plan, request)
                    or request["local"].strip("[]") not in listener["addresses"]):
                raise ValueError("Use an approved connection.")
            if not admin["web"]:
                if action == "status":
                    return dict(web=False, policy=admin["policy"])
                raise ValueError("Web permission is disabled.")
        if action == "status":
            if not web:
                view["history"] = [dict(i, last_seen=i["last_seen"].isoformat(),
                                        ended=i["ended"].isoformat()) for i in record["history"]]
            return view
        record["approvals"] = active
        record["history"].extend(dict(i, ended=now, reason="expired") for i in expired)
        _change(request, view, admin, record, now)
        boot._write_record(control, record)
        detail = {key: request[key] for key in ("action", "interface", "subnet", "value")
                  if key in request}
        network_events.record(control, ident, {"status": "decision"}, record["approvals"],
                              signals={}, actor="owner via HTTPS" if web else "console operator",
                              action=json.dumps(detail, sort_keys=True))
    return {"accepted": True}


def handle_socket(reader, writer):
    """One bounded JSON request from the Books service account. No shell access."""
    try:
        line = reader.readline(2049)
        if len(line) > 2048 or not line.endswith(b"\n"):
            raise ValueError
        message = json.loads(line)
        if not isinstance(message, dict) or any(type(v) is not str for v in message.values()):
            raise ValueError
        response = decide(message, web=True)
    except Exception:
        response = {"error": "unavailable"}
    writer.write(json.dumps(response).encode() + b"\n")
    writer.flush()


if __name__ == "__main__":
    if os.geteuid() != 0:
        raise SystemExit("Requires the local operator service")
    handle_socket(sys.stdin.buffer, sys.stdout.buffer)
