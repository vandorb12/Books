"""Private native Books service. No credentials on the command line.

Startup never creates a book (M12-001, UPGRADE_ROADMAP.md §Persistent
installation). The launcher inspects the installation identity first: an
existing recognized book starts, a blank installation stays stopped until an
explicit initialization consumes the one-time installer authorization held
outside book storage, and missing, wrong or incomplete storage stops with
recovery guidance.

Freeze, status and thaw are local operator commands (M12-002,
UPGRADE_ROADMAP.md §Proposed operator flow step 2). The durable hold lives in
book storage, so a restart stays frozen; while a hold is recorded the web
process serves only the 503 maintenance page without starting Django, and
reminder scans, password recovery, operator checks, initialization and migrate
refuse before the book database is opened. Exactly one instance may hold the
writer lock for a book.

backup and verify-backup are local operator commands for the next flow step
(M12-003, UPGRADE_ROADMAP.md §Proposed operator flow step 3): `backup` takes a
verified full private copy of the frozen installation into a new destination
outside book storage, holding the maintenance transition and drain locks for its
whole duration, and `verify-backup` re-verifies such a copy from its own bytes.
Neither serves traffic, runs a reminder, or migrates anything.

`first-backup` is the guided setup's first Books backup (M13-005, DEC-ONBOARD-008), also a
local operator command with no web grant and no browser action. It runs on an open book and
reuses the daily snapshot primitive (recovery.copy_staging) into a new private absolute
directory, holding the same transition and drain locks for its whole duration, re-inspecting
the installation inside them, and recording the durable first_backup setup marker with a
timestamp only after the snapshot verifies. The snapshot is settled book storage — the pinned
database plus its documents and evidence — because the transient maintenance lock anchors this
command itself holds are excluded from the copy and the SQLite companions its verification open
leaves are cleared. It is not the maintenance copy: `backup` stays the held-source copy for the
rollback procedure, and nothing here changes it.

`migrate-job` is the approved one-shot operator migration (M12-004,
UPGRADE_ROADMAP.md §Proposed operator flow step 4). It runs only while the book is
frozen, requires a verified recovery copy that still matches the book's current state
and evidence, rehearses the real migrations on an isolated clone, and converts only
against the operator's approval digest. It records its progress durably, stays held
afterwards for the return-to-service check, and never repeats itself. No other command
and no ordinary startup applies a migration.

`return-service` and `restore` are the return-to-service gate and the clean rollback
drill (M12-005, UPGRADE_ROADMAP.md §Proposed operator flow steps 5 and 6).
`return-service` compares the held book against its verified baseline — integrity,
migration state, balances, receivables, invoice and work counts, document bytes, owner
authentication and reminder settings — reopens it exactly once after validation,
invalidating stale sessions, and refuses with restore guidance when a check failed.
`restore` stages a verified recovery copy into a new clean target held for the matching
prior-release checks; it never overwrites, never switches the installation, and refuses
once new writes have resumed or the book's release has been retired. `return-restored` then
reopens only such a staged target, re-bound to the exact verified copy it was staged from and
run under the matching prior release itself: the manifest and migration tree actually running
here must be the ones that copy declares. Before the target opens it retires the original
book's release durably, so no command reopens the retired book or returns a second staged
target; Books never switches the installation.

`start` serves in one of two modes, chosen by the installation profile (M12-008,
DEC-NET-001). A profile that names no mode keeps the existing reverse-proxy path exactly as
before: its hostname and trusted proxy are validated as they always were, the bind is port
8080, and only the trusted proxy's forwarded protocol header is accepted. A profile that
names `"mode": "builtin"` serves HTTPS inside the guest: the launcher reads the root-prepared
`/run/books-network/listener.json` and the fixed `leaf.pem` and `leaf.key` beside it, then
binds gunicorn directly to each approved private address on port 443, bracketing an IPv6
literal and never binding anything else. No forwarded header is trusted in that mode, and
Django's allowed hosts are the approved addresses (an IPv6 literal bracketed, as Django
matches its host list), so an IPv6 Host literal is checked as rigorously as an IPv4 one.
A missing listener, a foreign installation id, a non-private,
bracketed or non-literal address, an IPv6 address while the IPv6 switch is off, or a
certificate and key that do not load as one pair closes service instead of falling back to
HTTP, maintenance included; the maintenance page and the writer and admission locks behave
as they always have. Before serving, the built-in path prints a boot console report
(DEC-NET-001 "usable IPv4 and IPv6 HTTPS links ... at boot"): one `https://` link per
approved address currently present on a usable interface, IPv6 literals bracketed, IPv4
first, beside the approved addresses that are not present yet — a delayed DHCP lease is
reported with its guidance and retried on the next service start, never a reinstall —
and the private interfaces awaiting approval, which are reported but never bound. The
binds stay exactly the approved listener set, so listener configuration, host checks and
(the M12-009 leaf) certificate coverage change together; the live report is
advisory and writes no state. When address discovery is unavailable on the host the
report says so plainly rather than inventing one. No pairing code, bootstrap value or
key material appears in any report line. `issue-network` and `network-root` are the
operator commands for the installation's own certificate authority (M12-009,
DEC-NET-001 and DEC-NET-002): the first creates the authority once outside book storage
and issues or renews the leaf for exactly the approved addresses plus the optional
hostname, printing the public root's SHA-256 fingerprint for the guided trust step; the
second prints that public root and fingerprint without creating or issuing anything.
Neither opens a book, binds a socket or serves a request, and neither prints private key
material. `tls-readiness` reports what this host's TLS stack can and cannot do for the
built-in listener (M12-013, DEC-NET-014): the TLS 1.3 minimum Books enforces, whether this
host offers the hybrid post-quantum key-agreement group, and the dated browser and stack
gate that has to pass before a post-quantum certificate is safe to install. The built-in
command line carries this release's own TLS policy file, so the listener gunicorn builds —
serving path or maintenance page — carries that floor, while a proxy installation is
untouched and keeps its own TLS policy. Preparing `/run/books-network` and the installer's
network choice remain the
next slice: the launcher only consumes what root prepared, and nothing here claims a
served HTTPS installation.
"""
import json
import os
from pathlib import Path
import sys

APP = Path(__file__).resolve().parent
sys.path[:0] = [str(APP), str(APP / "vendor")]
import installation  # noqa: E402  (stdlib only; safe before Django)
import issuer  # noqa: E402  (its cryptography imports happen inside the issuing functions)
import maintenance  # noqa: E402  (stdlib only; safe before Django)
import recovery  # noqa: E402  (stdlib only; safe before Django)
import migration_job  # noqa: E402  (stdlib only; safe before Django)
import network_selection as netsel  # noqa: E402  (stdlib only; safe before Django)
import return_service  # noqa: E402  (stdlib only; safe before Django)
import tls_policy  # noqa: E402  (stdlib only; safe before Django)

STATE = Path(os.environ.get("BOOKS_STATE_DIR", "/var/lib/books"))
PROFILE = Path(os.environ.get("BOOKS_PROFILE", "/etc/books/installation.json"))
LEDGER = Path(os.environ.get("BOOKS_INSTALL_RECORD", "/var/lib/books-init/installation.json"))
NETWORK = Path(os.environ.get("BOOKS_NETWORK_DIR", "/run/books-network"))
MANIFEST = APP / "release.json"


def configure(profile, key, hosts=None):
    """Environment for the Django process. Writes nothing.

    The serving mode always comes from the validated profile: a built-in
    installation names `builtin` and clears any ambient `BOOKS_PROXY_IP` from the
    environment, and a proxy installation names `proxy` beside its one trusted
    proxy. The WSGI boundary and `config.native_settings` therefore consult this
    installation's profile, never a leftover variable. A built-in installation's
    allowed hosts are the approved listener addresses (plus the optional
    hostname), in the canonical unbracketed form Django's host normalization
    compares, so an IPv6 literal is checked as well as an IPv4 one."""
    os.umask(0o077)
    environment = {"DJANGO_SETTINGS_MODULE": "config.native_settings", "DJANGO_DEBUG": "0",
                   "DJANGO_SECRET_KEY": key, "DJANGO_DATA_DIR": str(STATE),
                   "DJANGO_ALLOWED_HOSTS": ",".join(hosts if hosts is not None else [profile["host"]]),
                   "BOOKS_PAIRING_HASH": profile["pairing"], "BOOKS_SERVE_MODE": profile["mode"]}
    if profile["mode"] == "proxy":
        environment["BOOKS_PROXY_IP"] = profile["proxy"]
    if profile.get("_expert_http"):
        environment["BOOKS_SERVE_MODE"] = "expert-http"
    os.environ.update(environment)
    if profile["mode"] == "builtin":
        os.environ.pop("BOOKS_PROXY_IP", None)


def inspect():
    """Offline preflight: profile, release manifest, book storage and the
    installation record outside storage. Returns (profile, manifest, facts)."""
    try:
        profile = installation.load_profile(PROFILE)
        manifest = installation.load_manifest(MANIFEST)
    except installation.InstallationError as problem:
        return None, None, installation.blocked(str(problem))
    return profile, manifest, installation.preflight(STATE, profile, manifest, LEDGER)


def _summary(facts):
    keys = ("storage", "identity", "ledger", "maintenance", "schema_compatible", "database_head",
            "database_migrations", "database_anchor", "document_roots",
            "may_start", "may_maintain", "may_initialize")
    report = {name: facts[name] for name in keys}
    report["reasons"] = facts["reasons"] + facts["upgrade"]
    report["guidance"] = facts["guidance"]
    return report


def _stop(facts):
    print(json.dumps(_summary(facts), sort_keys=True), file=sys.stderr, flush=True)
    raise SystemExit(1)


def _thaw_preflight():
    """The authorized recovery gate (M12-002). maintenance.thaw calls this after
    it has drained in-flight work and while it still holds the transition lock,
    just before clearing the operator hold. It re-inspects the installation and
    requires a recognized, intact book whose applied core migration set matches
    this release exactly. A missing, swapped or incompatible book keeps the hold
    in force, so an operator can never reopen a book this release cannot safely
    serve. The separate schema_compatible fact is measured before the hold note,
    so consulting it while frozen is sound."""
    _profile, _manifest, current = inspect()
    if not current["may_maintain"]:
        return False, ("the book is not a recognized, intact installation: "
                       + "; ".join(current["reasons"] or [current["guidance"]]))
    if not current["schema_compatible"]:
        return False, ("the book's schema is not exactly compatible with this release; "
                       "restore the matching release or run the approved migration job "
                       "before service")
    return True, ""


def _require_open(facts):
    """No command writes or runs against a book under a recorded hold (M12-002:
    no reminder or command writes during a freeze)."""
    if facts["maintenance"] != maintenance.OPEN:
        facts["reasons"].insert(0, "The book is under a maintenance hold ("
                                   + facts["maintenance"] + "); the command refused.")
        _stop(facts)


def _gunicorn(listen, application, proxy=None):
    # The packaged Linux vendor supplies gunicorn; a host without it cannot
    # serve, and nothing here pretends otherwise.
    try:
        from gunicorn.app.wsgiapp import run
    except ImportError:
        raise SystemExit("The gunicorn serving stack is not installed on this host.")
    sys.argv = ["gunicorn", "--workers=1", "--no-control-socket", "--bind=" + listen + ":8080",
                "--timeout=90", application]
    if proxy:
        sys.argv.insert(5, "--forwarded-allow-ips=" + proxy)
    run()


def bind_literal(address):
    """One gunicorn bind for one approved address: the fixed HTTPS port, with the
    IPv6 literal bracketed the way a socket address is written."""
    return address_literal(address) + f":{installation.HTTPS_PORT}"


def address_literal(address):
    """An approved address as a host name: bracketed when it is an IPv6 literal, which
    is both how a socket address and how Django's ALLOWED_HOSTS entry for an IPv6
    literal are written. The listener file itself keeps it unbracketed."""
    return f"[{address}]" if ":" in address else address


def builtin_argv(binds, tls, application):
    """The exact gunicorn command line for built-in HTTPS: one explicit bind per
    approved address on port 443, the root-prepared TLS pair, this release's own TLS
    policy file (M12-013, DEC-NET-014: TLS 1.3 minimum and the hybrid post-quantum group
    where this host offers it), and no forwarded-header trust of any kind — the empty
    `--forwarded-allow-ips=` states that trust explicitly, overriding gunicorn's default
    loopback trust — with no proxy port and no wildcard bind."""
    if not binds:
        raise SystemExit("Built-in HTTPS refuses to serve with no approved address.")
    argv = ["gunicorn", "--workers=1", "--no-control-socket", "--forwarded-allow-ips="]
    argv += ["--config=python:" + tls_policy.CONFIG_MODULE]
    argv += ["--bind=" + bind for bind in binds]
    argv += ["--timeout=90", "--certfile=" + tls["cert"], "--keyfile=" + tls["key"], application]
    return argv


def _gunicorn_builtin(binds, tls, application, *, expert=False):
    try:
        from gunicorn.app.wsgiapp import run
    except ImportError:
        raise SystemExit("The gunicorn serving stack is not installed on this host.")
    if expert:
        if tls is not None or not binds:
            raise SystemExit("Expert HTTP requires approved addresses.")
        sys.argv = ["gunicorn", "--workers=1", "--no-control-socket", "--forwarded-allow-ips=",
                    *("--bind=" + bind for bind in binds), "--timeout=90", application]
    else:
        sys.argv = builtin_argv(binds, tls, application)
    run()


def _hosts(profile, listener):
    """Host names Django will accept for this installation: every approved listener
    address, plus the optional profile hostname. Django validates a Host header by
    splitting `host:port` first, so an IPv6 literal is only matched against a bracketed
    ALLOWED_HOSTS entry; the bracketed form is what the host list carries, while the
    listener file itself keeps the address unbracketed."""
    names = [profile["host"]] if profile["host"] else []
    return names + [address_literal(address) for address in listener["addresses"]]


def _builtin_access(profile, facts):
    """Validate the root-prepared listener and TLS pair before anything serves.
    Either refusal closes service; there is no HTTP fallback, maintenance included.
    The release's own TLS policy (M12-013, DEC-NET-014) is verified the same way: a host
    whose TLS stack cannot carry the TLS 1.3 minimum closes service rather than serve
    under a weaker floor."""
    listener, refusal = installation.load_listener(NETWORK, profile["installation_id"],
                                                   profile["ipv6"])
    if listener is None:
        facts["reasons"].insert(0, refusal)
        _stop(facts)
    tls, refusal = installation.load_tls_pair(NETWORK)
    if tls is None:
        facts["reasons"].insert(0, refusal)
        _stop(facts)
    try:
        tls_policy.verify_host_can_enforce()
    except tls_policy.TLSPolicyError as problem:
        facts["reasons"].insert(0, str(problem) + "; built-in HTTPS closes rather than serve "
                                   "under a weaker protocol floor")
        _stop(facts)
    return listener, tls


def _network_report(profile, listener, runner=None):
    """The boot console report for built-in HTTPS (M12-008, DEC-NET-001): which
    approved addresses are usable right now, printed as HTTPS links with bracketed
    IPv6 literals. Discovery reads live addresses only (injectable `runner`); the
    report writes no state and binds nothing. The binds stay the approved listener
    set, so listener configuration, host checks and certificate coverage change
    together; a delayed DHCP lease is named with its guidance and retried on the
    next service start rather than reinstalled. Private interfaces that are not
    approved are named as pending (DEC-NET-003) and never bound. No pairing code,
    bootstrap value or key material is ever part of the report."""
    approved = list(listener["addresses"])
    try:
        groups, _skipped = netsel.group_interfaces(netsel.discover(runner),
                                                   ipv6_enabled=profile["ipv6"])
    except netsel.NetworkDiscoveryError as problem:
        return {"links": netsel.https_links([{"interface": "", "subnet": "",
                                              "addresses": approved}],
                                             ipv6_enabled=profile["ipv6"]),
                "missing": [], "pending": [],
                "note": ("Live address discovery is unavailable (" + str(problem)
                         + "); the approved listener addresses are served as prepared, "
                         "and no live link check is claimed.")}
    live = {text for group in groups for entry in group["subnets"]
            for text in entry["addresses"]}
    live_routes = [{"interface": group["name"], "subnet": entry["subnet"],
                    "addresses": [text for text in entry["addresses"] if text in approved]}
                   for group in groups for entry in group["subnets"]
                   if any(text in approved for text in entry["addresses"])]
    pending = sorted(({"interface": group["name"], "subnet": entry["subnet"]}
                      for group in groups for entry in group["subnets"]
                      if not any(text in approved for text in entry["addresses"])),
                     key=lambda route: (route["interface"], route["subnet"]))
    return {"links": netsel.https_links(live_routes, ipv6_enabled=profile["ipv6"]),
            "missing": [address for address in approved if address not in live],
            "pending": [{"interface": route["interface"], "subnet": route["subnet"]}
                        for route in pending],
            "note": netsel.NO_ADDRESS_GUIDANCE if not live_routes else ""}


def _print_links(links, note):
    """Console links the operator can actually open, printed plainly beside the
    machine-readable report. Bracketed IPv6 literals, fixed port, nothing else."""
    for link in links:
        print("HTTPS access: " + link, flush=True)
    if note:
        print("Network report: " + note, flush=True)


def _builtin_hosts(profile):
    """Host names for a Django command run by this installation (scan_reminders,
    changepassword, check). A proxy installation keeps its profile host unchanged.
    A built-in installation carries its approved listener addresses when one is
    prepared; otherwise it falls back to the profile hostname when it has one. A
    built-in installation with neither closes with the listener's recovery guidance
    rather than running Django with an empty host list, which `check --deploy`
    would rightly refuse. Commands never serve traffic, so they do not require the
    leaf; only `start` opens the TLS listener."""
    if profile["mode"] != "builtin":
        return None
    listener, refusal = installation.load_listener(NETWORK, profile["installation_id"],
                                                   profile["ipv6"])
    if listener is not None:
        return _hosts(profile, listener)
    if profile["host"]:
        return [profile["host"]]
    raise installation.InstallationError(refusal)


def _issue_network():
    """`server.py issue-network` (M12-009, DEC-NET-001 and DEC-NET-002): create this
    installation's private certificate authority once, outside book storage, and issue or
    renew the built-in HTTPS leaf covering exactly the approved listener addresses plus the
    optional hostname. Nothing is served and no book is opened. The console prints the
    public root's SHA-256 fingerprint, which is what the owner compares on each device
    before trusting it; no private key, pairing code or bootstrap value is printed. After
    an approved address changes the command is run again: the same authority renews the
    leaf, so already-trusted devices keep working and the fingerprint does not change."""
    try:
        report = issuer.issue_network()
    except issuer.IssuerError as problem:
        raise SystemExit("Network certificate issuance refused: " + str(problem))
    print(json.dumps(report, sort_keys=True), flush=True)
    print("Public root fingerprint: " + report["ca_sha256"], flush=True)
    print("Certificate covers: " + ", ".join(report["covered"]), flush=True)
    print("Trust that fingerprint on each device before entering the pairing code; "
          "run server.py network-root to print the public root.", flush=True)


def _network_root():
    """`server.py network-root` (M12-009, DEC-NET-002): print the public root and its
    fingerprint for the guided trust step. It creates and issues nothing, and prints no
    private material."""
    try:
        report = issuer.network_root()
    except issuer.IssuerError as problem:
        raise SystemExit("Public root unavailable: " + str(problem))
    print(report["ca_pem"], end="", flush=True)
    print("Public root fingerprint: " + report["ca_sha256"], flush=True)
    print("Valid until: " + report["ca_not_after"]
          + ("" if report["ca_valid"] else " (this authority has expired)"), flush=True)


def _tls_readiness():
    """`server.py tls-readiness` (M12-013, DEC-NET-014): report what this host's TLS stack
    can and cannot do for the built-in HTTPS listener, what protocol floor Books enforces,
    which certificate algorithms the installation's issuer uses today, and the dated
    browser-and-stack gate that has to pass before a post-quantum certificate is safe to
    install. It opens no book, binds nothing, writes nothing and serves nothing, and prints
    no key, pairing or bootstrap material."""
    report = tls_policy.readiness()
    print(json.dumps(report, sort_keys=True), flush=True)
    print("TLS floor: " + report["minimum_version"] + " minimum on the built-in listener.",
          flush=True)
    print("Post-quantum key agreement: " + report["post_quantum_key_agreement"], flush=True)
    print("Certificates issued today: root " + report["certificates"]["root"] + ", leaf "
          + report["certificates"]["leaf"] + "; post-quantum certificates: "
          + report["certificates"]["post_quantum_certificates"] + ".", flush=True)
    print("Run this command on the installation's own host: the answer is about that host, "
          "and it claims no served connection or negotiated group.", flush=True)


def _take_writer(facts):
    """Exactly one instance may own the writable book (UPGRADE_ROADMAP.md
    §Persistent installation: "Only one instance owns the writable book")."""
    global WRITER
    if WRITER is None:
        writer, refusal = maintenance.writer_lock()
        if writer is None:
            facts["reasons"].insert(0, refusal)
            _stop(facts)
        WRITER = writer  # held for the whole process lifetime
    return True


def _serve(facts, profile, access=None):
    _take_writer(facts)
    if facts["maintenance"] == "invalid":
        facts["reasons"].insert(0, "The maintenance record is invalid; service stays closed "
                                   "until the record is verified.")
        _stop(facts)
    if profile["mode"] == "builtin":
        # Built-in HTTPS (M12-008): the launcher binds the approved addresses itself
        # and terminates TLS at the listener. A frozen book answers on the same TLS
        # binds — there is no HTTP fallback, not even for the maintenance page — and no
        # forwarded header is ever trusted. The boot report names the usable links on
        # the approved addresses, what is still awaiting a delayed lease, and what is
        # pending approval; it binds and writes nothing new.
        listener, tls = access if access is not None else _builtin_access(profile, facts)
        if profile.get("_expert_http"):
            binds = [f"{address_literal(ip)}:{installation.HTTP_PORT}" for ip in listener["addresses"]]
            print("WARNING Unencrypted HTTP exposes passwords and book data.", flush=True)
            for bind in binds:
                print(f"http://{bind}/", flush=True)
            _gunicorn_builtin(binds, None, "maintenance:maintenance_app"
                              if facts["maintenance"] != maintenance.OPEN
                              else "config.native_wsgi:application", expert=True)
            return
        report = _network_report(profile, listener)
        binds = [bind_literal(address) for address in listener["addresses"]]
        serving_policy = tls_policy.policy()
        _print_links(report["links"], report["note"])
        print("TLS policy: " + serving_policy["minimum_version"] + " minimum; post-quantum "
              "key agreement: " + serving_policy["post_quantum_key_agreement"], flush=True)
        print(json.dumps({"serving": "built-in HTTPS", "binds": binds,
                          "links": report["links"], "missing": report["missing"],
                          "pending": report["pending"], "note": report["note"],
                          "tls": serving_policy,
                          "maintenance": facts["maintenance"],
                          "identity": facts["identity"]}, sort_keys=True), flush=True)
        _gunicorn_builtin(binds, tls, "maintenance:maintenance_app"
                          if facts["maintenance"] != maintenance.OPEN
                          else "config.native_wsgi:application")
        return
    proxy = profile["proxy"]
    listen = "127.0.0.1" if proxy.startswith("127.") else "0.0.0.0"
    if facts["maintenance"] != maintenance.OPEN:
        # Restart respects the freeze: serve the maintenance page only. Django
        # is never configured and the book database is never opened.
        print(json.dumps({"maintenance": facts["maintenance"], "serving": "maintenance page only",
                          "identity": facts["identity"]}, sort_keys=True), flush=True)
        _gunicorn(listen, "maintenance:maintenance_app")
        return
    _gunicorn(listen, "config.native_wsgi:application", proxy)


def _command(profile, facts, mode, args):
    """A command is admitted with the shared in-flight lock held for its whole
    run, so a freeze drains it to a complete commit or abort before acknowledging."""
    if facts["maintenance"] != maintenance.OPEN:
        _require_open(facts)
    try:
        hosts = _builtin_hosts(profile)
    except installation.InstallationError as problem:
        facts["reasons"].insert(0, problem.args[0])
        _stop(facts)
    admission = maintenance.admit()
    if admission is None:
        facts["reasons"].insert(0, "The book admission lock is unavailable; the command refused.")
        _stop(facts)
    try:
        try:
            reopened = maintenance.status(STATE)
        except maintenance.MaintenanceError:
            reopened = "invalid"
        if reopened != maintenance.OPEN:
            admission.release()
            _require_open({**facts, "maintenance": reopened})
        connections = _django(profile, installation.read_key(STATE), hosts)
        try:
            from django.core.management import call_command
            call_command(mode, *args)
        finally:
            connections.close_all()
    finally:
        admission.release()


def _django(profile, key, hosts=None):
    configure(profile, key, hosts)
    import django
    django.setup()
    from django.db import connections
    return connections


WRITER = None  # the writer lock, held in this process for the whole serving lifetime


def initialize(profile, manifest, *, lab_data=False):
    """Explicit initialization of a blank installation: key, real migrations,
    then the identity binding and the consumed installer authorization."""
    key = installation.prepare_new(STATE, profile, manifest, LEDGER)
    connections = _django(profile, key)
    from django.core.management import call_command
    try:
        call_command("migrate", interactive=False, verbosity=0)
        if lab_data:
            from core.installation_lab import populate_blank_lab
            populate_blank_lab()
    finally:
        connections.close_all()
    record = installation.finalize_new(STATE, profile, manifest, LEDGER,
                                       installation.identity_of(key))
    print(json.dumps({"initialized": record["book_identity"],
                      "migration_head": record["migration_head"]}, sort_keys=True), flush=True)


def _initialize(profile, manifest, *, lab_data=False):
    try:
        initialize(profile, manifest, lab_data=lab_data)
    except installation.InstallationError as problem:
        print("Initialization stopped: " + str(problem), file=sys.stderr, flush=True)
        raise SystemExit(1)


def main():
    mode, *args = sys.argv[1:]
    lab_data = mode in ("init", "new") and args == ["--lab-data"]
    if (mode in ("init", "new") and args and not lab_data) or ("--lab-data" in args and not lab_data):
        raise SystemExit("Only fresh init or new accepts a single --lab-data flag.")
    profile, manifest, facts = inspect()
    if lab_data and not facts["may_initialize"]:
        raise SystemExit("Lab data is only available during fresh installation.")
    if mode == "preflight":
        print(json.dumps(_summary(facts), sort_keys=True), flush=True)
        raise SystemExit(0 if facts["may_start"] or facts["may_initialize"] else 1)
    if mode == "status":
        # Operator status: what the launcher would do, the recorded hold, and the
        # approved maintenance job's recorded progress (M12-004).
        print(json.dumps({"maintenance": facts["maintenance"],
                          "migration_job": migration_job.summary(STATE), **_summary(facts)},
                         sort_keys=True), flush=True)
        return
    if mode == "issue-network":
        # The installation's own certificate authority and leaf (M12-009). Independent of
        # book state: it opens no book, binds nothing and writes only outside book storage.
        _issue_network()
        return
    if mode == "network-root":
        _network_root()
        return
    if mode == "tls-readiness":
        # What this host's TLS stack can do for built-in HTTPS (M12-013, DEC-NET-014).
        # Independent of book state: it opens no book, binds nothing and writes nothing.
        _tls_readiness()
        return
    if mode == "init":
        # First boot of a prepared installer, and a no-op for every later boot.
        if facts["may_start"] or facts["maintenance"] != maintenance.OPEN:
            print(json.dumps({"recognized": facts["identity"], "storage": facts["storage"],
                              "maintenance": facts["maintenance"]}, sort_keys=True), flush=True)
            return
        if not facts["may_initialize"]:
            _stop(facts)
        _initialize(profile, manifest, lab_data=lab_data)
        return
    if mode == "new":
        if facts["maintenance"] != maintenance.OPEN:
            facts["reasons"].insert(0, "A maintenance hold is recorded; nothing is initialized.")
            _stop(facts)
        if facts["may_start"] or facts["may_maintain"]:
            facts["reasons"].append("A book is already installed. Startup uses it.")
            facts["may_initialize"] = False
            _stop(facts)
        if not facts["may_initialize"]:
            _stop(facts)
        _initialize(profile, manifest, lab_data=lab_data)
        return
    if mode == "migrate":
        # An operator migrate reports the installation inventory and stops. It never
        # applies migrations, so no operator command can bypass the approved job.
        print(json.dumps(_summary(facts), sort_keys=True), flush=True)
        raise SystemExit("Migration is only run by the approved maintenance job: server.py "
                         "migrate-job <verified recovery copy> [approval digest].")
    if mode == "freeze":
        timeout = float(args[0]) if args else None
        if facts["storage"] not in ("book", "book-legacy"):
            facts["reasons"].insert(0, "There is no installed book to freeze.")
            _stop(facts)
        ok, result = maintenance.freeze(timeout=timeout)
        print(json.dumps(result, sort_keys=True), flush=True)
        if not ok:
            raise SystemExit("Freeze refused: " + result["reason"])
        return
    if mode == "thaw":
        timeout = float(args[0]) if args else None
        ok, result = maintenance.thaw(timeout=timeout, verify=_thaw_preflight)
        print(json.dumps(result, sort_keys=True), flush=True)
        if not ok:
            raise SystemExit("Thaw refused: " + result["reason"])
        return
    if mode == "backup":
        # The recovery copy is a local operator action taken while the book is
        # frozen (UPGRADE_ROADMAP.md step 2 then step 3). create_copy holds the
        # maintenance transition lock and the exclusive drain lock for its whole
        # duration, so nothing is admitted mid-copy and the freeze cannot be
        # lifted underneath it.
        if facts["storage"] not in ("book", "book-legacy"):
            facts["reasons"].insert(0, "There is no installed book to copy.")
            _stop(facts)
        if facts["maintenance"] != maintenance.FROZEN:
            facts["reasons"].insert(0, "The recovery copy is taken while the book is frozen; "
                                       "run server.py freeze first.")
            _stop(facts)
        if not args:
            raise SystemExit("backup needs a new private destination directory outside book storage")
        try:
            verified = recovery.create_copy(STATE, PROFILE, LEDGER, MANIFEST, Path(args[0]))
        except recovery.RecoveryError as problem:
            raise SystemExit("Recovery copy refused: " + str(problem))
        print(json.dumps({"destination": str(Path(args[0])), "verified": verified["verified"],
                          **recovery.facts(Path(args[0]))}, sort_keys=True), flush=True)
        return
    if mode == "verify-backup":
        # Re-verify one recovery copy from its own bytes only. When this
        # installation holds a recognized book, the copy is also bound to it: a
        # copy that does not belong to the active book is refused.
        if not args:
            raise SystemExit("verify-backup needs the recovery copy directory")
        recognized = facts["storage"] in ("book", "book-legacy")
        try:
            report = recovery.verify_copy(Path(args[0]),
                                          state=STATE if recognized else None,
                                          ledger_path=LEDGER if recognized else None)
        except recovery.RecoveryError as problem:
            raise SystemExit("Recovery copy verification refused: " + str(problem))
        print(json.dumps({"destination": str(Path(args[0])), **report}, sort_keys=True), flush=True)
        return
    if mode == "first-backup":
        # The guided setup's first Books backup (M13-005, DEC-ONBOARD-008) is a local operator
        # action: PERMISSIONS.md §Authority by operation gives backup to the operator's local
        # procedure alone, and this slice adds no route, view or browser action, so no web grant
        # reaches it. Unlike `backup`, which is the manifest-pinned maintenance copy taken while
        # the book is frozen for the rollback procedure, this runs on an OPEN book and reuses the
        # daily snapshot primitive (recovery.copy_staging, scripts/snapshot_books.py) into a new
        # private absolute directory outside book storage: never overwritten, links refused, and
        # never inside the book, the installation record, the settings, the network key storage or
        # the release tree. It holds the maintenance transition lock and the exclusive drain for
        # its whole duration with a bounded timeout, so nothing is admitted mid-snapshot and no
        # freeze or thaw can start or lift underneath it, then re-inspects the installation inside
        # those locks and requires the matching installation record and a compatible schema. Only
        # after the snapshot verifies does it record the durable first_backup setup marker through
        # the trusted native Django setup, with a timestamp and no path or credential. A refusal
        # writes nothing, so a retry is safe. It changes no existing backup, restore, migration or
        # maintenance behavior, and it claims no off-site storage and no tested restore.
        if facts["storage"] not in ("book", "book-legacy"):
            facts["reasons"].insert(0, "There is no installed book to back up.")
            _stop(facts)
        if facts["maintenance"] != maintenance.OPEN:
            facts["reasons"].insert(0, "The first backup runs while the book is open; while a hold is "
                                       "recorded use server.py freeze then server.py backup instead.")
            _stop(facts)
        if facts["ledger"] != "match" or not facts["schema_compatible"]:
            facts["reasons"].insert(0, "The first backup requires this installation's matching record "
                                       "and a book schema compatible with this release.")
            _stop(facts)
        if len(args) != 1:
            raise SystemExit("first-backup needs one new absolute private destination directory "
                             "outside book storage")
        try:
            key = installation.read_key(STATE)
        except installation.InstallationError as problem:
            facts["reasons"].insert(0, str(problem))
            _stop(facts)
        connections = _django(profile, key)
        try:
            from core import onboarding_backup
            report = onboarding_backup.first_backup(
                STATE, PROFILE, LEDGER, MANIFEST, Path(args[0]),
                protected=(STATE, LEDGER.parent, PROFILE.parent, NETWORK, APP))
        except onboarding_backup.BackupRefused as problem:
            raise SystemExit("First backup refused: " + str(problem))
        finally:
            connections.close_all()
        print(json.dumps({"destination": str(Path(args[0])), **report}, sort_keys=True), flush=True)
        return
    if mode == "migrate-job":
        # The approved one-shot operator conversion (M12-004). It is a local operator
        # action taken while the book is frozen, after `backup`: it takes the
        # maintenance transition lock and the exclusive drain for its whole duration,
        # so it is the only writer and the freeze cannot be lifted underneath it.
        # Without an approval digest it plans and rehearses and stops; with one it
        # converts once, validates, and leaves the book held for the return-to-service
        # check. It never repeats itself and no other command migrates.
        if facts["storage"] not in ("book", "book-legacy"):
            facts["reasons"].insert(0, "There is no installed book to migrate.")
            _stop(facts)
        if facts["maintenance"] != maintenance.FROZEN:
            facts["reasons"].insert(0, "The migration job runs only while the book is frozen: run "
                                       "server.py freeze, then server.py backup, then this command.")
            _stop(facts)
        if not args:
            raise SystemExit("migrate-job needs the verified recovery copy directory "
                             "[and the approval digest it reports]")
        try:
            report = migration_job.run(STATE, PROFILE, LEDGER, MANIFEST, Path(args[0]),
                                       approval=args[1] if len(args) > 1 else None)
        except migration_job.MigrationError as problem:
            raise SystemExit("Migration job refused: " + str(problem))
        print(json.dumps({"destination": str(Path(args[0])), **report}, sort_keys=True), flush=True)
        return
    if mode == "return-service":
        # The return-to-service gate (M12-005, UPGRADE_ROADMAP.md step 5). It runs only
        # while the book is held, compares the book against the verified recovery copy the
        # migration job recorded (or, for a compatible replacement, the copy taken during
        # the freeze), and reopens exactly once after validation. A failed comparison
        # holds the freeze and names the rollback drill.
        if facts["storage"] not in ("book", "book-legacy"):
            facts["reasons"].insert(0, "There is no installed book to return to service.")
            _stop(facts)
        try:
            report = return_service.run(STATE, PROFILE, LEDGER, MANIFEST,
                                        copy=Path(args[0]) if args else None)
        except return_service.ReturnError as problem:
            raise SystemExit("Return to service refused: " + str(problem))
        print(json.dumps(report, sort_keys=True), flush=True)
        return
    if mode == "restore":
        # The clean rollback drill (M12-005, UPGRADE_ROADMAP.md step 6), taken before
        # reopening: stage the verified copy into a new private target held for the
        # matching prior-release checks. Nothing is overwritten and Books never switches
        # the installation itself; after new writes have resumed this refuses and both
        # states are preserved for reconciliation, and after a completed rollback cutover it
        # refuses a second target.
        if facts["storage"] not in ("book", "book-legacy"):
            facts["reasons"].insert(0, "There is no installed book to roll back.")
            _stop(facts)
        if len(args) < 2:
            raise SystemExit("restore needs <verified recovery copy> <new target directory>")
        try:
            report = return_service.restore(STATE, PROFILE, LEDGER, MANIFEST,
                                            Path(args[0]), Path(args[1]))
        except return_service.ReturnError as problem:
            raise SystemExit("Rollback restore refused: " + str(problem))
        print(json.dumps(report, sort_keys=True), flush=True)
        return
    if mode == "return-restored":
        # Explicitly reopen a staged rollback target (M12-005): re-check it against the exact verified
        # copy it was staged from, run it under the matching prior release (this launcher's manifest and
        # migration tree must be the ones that copy declares), and clear only the target's restoring
        # hold. Before that reopen the live book's release is retired durably and names the target: its
        # data and recorded job are preserved, its hold stays closed, and no command reopens it or
        # returns a second staged target. Books never switches the installation. It runs while the live
        # book is still held.
        if facts["storage"] not in ("book", "book-legacy"):
            facts["reasons"].insert(0, "There is no installed book whose rollback target to return.")
            _stop(facts)
        if len(args) < 2:
            raise SystemExit("return-restored needs <verified recovery copy> <staged target directory>")
        try:
            report = return_service.return_restored(STATE, PROFILE, LEDGER, MANIFEST,
                                                    Path(args[0]), Path(args[1]))
        except return_service.ReturnError as problem:
            raise SystemExit("Rollback return refused: " + str(problem))
        print(json.dumps(report, sort_keys=True), flush=True)
        return
    if not facts["may_maintain"]:
        _stop(facts)
    if mode == "start":
        if not facts["may_start"] and facts["maintenance"] == maintenance.OPEN:
            _stop(facts)
        _take_writer(facts)
        access = None
        if profile["mode"] == "builtin":
            # The listener and leaf are checked before any Django work, so a built-in
            # installation with no approved network or no usable TLS pair closes here
            # instead of serving something else.
            access = _builtin_access(profile, facts)
        if installation.expert_http(PROFILE, profile):
            profile = dict(profile, _expert_http=True)
        if facts["maintenance"] == maintenance.OPEN:
            # Never silently upgrade or serve an incompatible live installation.
            connections = _django(profile, installation.read_key(STATE),
                                  hosts=_hosts(profile, access[0]) if access else None)
            from django.core.management import call_command
            call_command("check", deploy=True, fail_level="WARNING")
            call_command("migrate", check_unapplied=True, interactive=False, verbosity=0)
            connections.close_all()
        _serve(facts, profile, access)
        return
    if mode in {"scan_reminders", "changepassword", "check"}:
        if not facts["may_start"]:
            # Incompatible schema stays out of Django: reminder scans, password
            # recovery and operator checks run only against a recognized book whose
            # migration set this release supports.
            _stop(facts)
        _command(profile, facts, mode, args)
        return
    raise SystemExit("Command unavailable")


if __name__ == "__main__":
    main()
