"""Built-in HTTPS policy and Gunicorn ssl_context hook (DEC-NET-014).

Use the host TLS stack for the handshake. The certificate library may
bundle a different OpenSSL. A group preference is not evidence that a
particular connection negotiated it. Preserve classical TLS 1.3 clients.
See DECISIONS.md for the migration rationale and deployment limits.
"""
import ssl

MINIMUM_NAME = "TLS 1.3"
MINIMUM_VERSION = ssl.TLSVersion.TLSv1_3

HYBRID_GROUP = "X25519MLKEM768"
HYBRID_NAME = "X25519 + ML-KEM-768 (hybrid, FIPS 203)"
CLASSICAL_GROUP = "X25519"

# What the installation's issuer actually uses today (deploy/native/issuer.py), stated here
# so the readiness report and the issued certificates can be checked against each other.
ROOT_ALGORITHM = "RSA-3072 signed with SHA-384"
LEAF_ALGORITHM = "EC P-384 signed with SHA-384"

CONFIG_MODULE = "tls_policy"  # gunicorn --config=python:tls_policy
GUNICORN_HOOK = "ssl_context"  # the only gunicorn setting this file defines

PINNED = "hybrid X25519+ML-KEM-768 pinned first, " + CLASSICAL_GROUP + " kept as fallback"
HOST_DEFAULT = ("hybrid X25519+ML-KEM-768 measured available on this host's TLS stack; Books "
                "leaves the host group list untouched so classical-only devices still connect")
UNVERIFIED = ("unverified on this interpreter: it offers no group preference API, so Books "
              "cannot measure this host's group list and leaves it untouched; OpenSSL 3.5 or "
              "newer ships the hybrid group X25519MLKEM768 and its defaults may offer it, but "
              "this report claims no hybrid capability it could not measure, and classical-only "
              "devices still connect")
UNAVAILABLE = ("unavailable on this host's TLS stack: classical key agreement only "
               "(standard post-quantum TLS groups were added in OpenSSL 3.5; this stack "
               "predates them)")


class TLSPolicyError(Exception):
    """The listener's TLS policy could not be stated, so service closes instead of
    serving under an unknown protocol floor."""


def group_preference_api():
    """The API this interpreter offers for choosing TLS key-agreement groups, or an empty
    string when it offers none that can express a preference.

    `SSLContext.set_groups` (Python 3.15 or newer) takes an ordered list.
    `SSLContext.set_ecdh_curve` (3.7 through 3.14) takes exactly one group name and
    replaces the whole default list; it is a replacement API, not a discovery or
    preference API, and it is used nowhere in this module."""
    if hasattr(ssl.SSLContext, "set_groups"):
        return "set_groups"
    return ""


def hybrid_available():
    """Measure whether this host's TLS stack knows the hybrid group: True, False, or
    None when this interpreter cannot measure it honestly.

    Where `set_groups` exists, a throwaway server context — no certificate, no key, no
    socket and no write — measures the answer directly. Where it does not, only the
    documented negative is claimable: OpenSSL before 3.5 ships no standard post-quantum
    TLS group (Ubuntu 24.04's 3.0.13 among them), so those hosts report False. OpenSSL
    3.5 or newer without a preference API reports None: the host may offer the hybrid
    group by default — the measured Ubuntu 26.04 guest does — but `set_ecdh_curve` is
    not a group discovery API and says nothing reliable in either direction, so this
    report refuses to guess from it or from the version alone."""
    if group_preference_api():
        probe = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        try:
            probe.set_groups([HYBRID_GROUP])
        except (ValueError, ssl.SSLError, OSError):
            return False
        return True
    if ssl.OPENSSL_VERSION_INFO[:2] < (3, 5):
        return False
    return None


def policy():
    """What this host allows Books to enforce on its own listener, measured once so the
    boot report and the serving process describe the same policy: the TLS 1.3 floor and
    what can honestly be said about post-quantum key agreement. `hybrid_group_available`
    is null when this interpreter cannot measure it, and nothing in this report turns a
    null into a capability."""
    api = group_preference_api()
    available = hybrid_available()
    pinned = bool(api) and available is True
    if pinned:
        summary = PINNED
    elif available is True:
        summary = HOST_DEFAULT
    elif available is None:
        summary = UNVERIFIED
    else:
        summary = UNAVAILABLE
    return {"minimum_version": MINIMUM_NAME,
            "post_quantum_key_agreement": summary,
            "hybrid_group": HYBRID_GROUP,
            "hybrid_group_available": available,
            "hybrid_group_pinned": pinned,
            "group_api": api or "none",
            "host_tls_stack": ssl.OPENSSL_VERSION,
            "applies_to": "the built-in HTTPS listener only; an external proxy "
                          "installation keeps its own TLS policy",
            "not_claimed": "no connection, negotiated group or device trust is claimed "
                           "by this report"}


def apply(context):
    """Apply the Books TLS policy to one already-loaded server context and report what
    was done. The TLS 1.3 floor is never lowered and never optional; the group preference
    is opportunistic, and a host that refuses it keeps its own group list rather than a
    Books-narrowed one. Nothing here falls back to HTTP: a TLS failure still closes
    service (DEC-NET-012)."""
    report = policy()
    try:
        context.minimum_version = MINIMUM_VERSION
    except ValueError as problem:  # a context that cannot carry the floor must not serve
        raise TLSPolicyError("this host's TLS stack cannot enforce the " + MINIMUM_NAME
                             + " minimum: " + str(problem)[:120]) from problem
    if report["hybrid_group_pinned"]:
        try:
            context.set_groups([HYBRID_GROUP, CLASSICAL_GROUP])
        except (ValueError, ssl.SSLError, OSError):
            # The preference was refused after the probe accepted the group name; keep the
            # host's own list rather than guessing at one, and keep the floor.
            report["hybrid_group_pinned"] = False
            report["post_quantum_key_agreement"] = HOST_DEFAULT
    return report


def ssl_context(conf, default_ssl_context_factory):
    """The gunicorn hook (the reason this module is also its configuration file): take the
    context gunicorn built from the root-prepared leaf and key, apply the Books policy to
    it, and hand that context back — gunicorn serves with whatever this returns. The same
    hook runs for the ordinary serving path and for the maintenance page, so a frozen book
    is served under the same floor."""
    context = default_ssl_context_factory()
    apply(context)
    return context


def verify_host_can_enforce():
    """Apply the policy to one throwaway server context before anything is printed as a
    usable link: no certificate, no key, no socket and no write. A host whose TLS stack
    cannot carry the floor raises, and the launcher closes service instead of serving
    under a weaker protocol or falling back to HTTP (DEC-NET-012)."""
    return apply(ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER))


def readiness():
    """The public readiness report behind `server.py tls-readiness`: what this host's TLS
    stack can and cannot do for Books, what Books enforces, what the issuer issues today,
    and the dated gate that has to pass before a post-quantum certificate is safe to
    install. It reads no book, opens no key, binds nothing, writes nothing and serves
    nothing, and it carries no private material."""
    report = policy()
    report["certificates"] = {"root": ROOT_ALGORITHM, "leaf": LEAF_ALGORITHM,
                              "post_quantum_certificates": "not issued"}
    report["post_quantum_certificate_gate"] = {
        "decision": "keep classical certificates until the owner's browsers verify a "
                    "post-quantum certificate, then switch the issuer under DEC-NET-002 "
                    "with every device enrolled again",
        "browser_trust": "Verify an ML-DSA chain in Firefox and all supported browsers "
                         "before changing the installation authority.",
        "host_stack": "Check the actual TLS library and policy. OpenSSL 3.5 introduced "
                      "built-in ML-DSA support.",
        "key_agreement_now": "A hybrid X25519+ML-KEM-768 exchange can use the current "
                             "certificate. Verify the negotiated group on the client.",
        "signature_algorithms_later": "Evaluate ML-DSA (FIPS 204) separately.",
        "measured_on_this_host": ssl.OPENSSL_VERSION}
    report["device_note"] = ("a TLS 1.3 minimum refuses a device whose browser cannot speak "
                             "TLS 1.3; that is the owner's chosen policy (DEC-NET-014), and "
                             "changing it is a release change, not a setting in the web app "
                             "or a file an operator can remove to revert the floor")
    return report
