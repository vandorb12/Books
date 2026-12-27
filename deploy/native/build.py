"""Build the private Ubuntu kits for each native installation target.

Two targets are built from one application tree (DECISIONS.md DEC-TECH-003,
M0_TECHNICAL_PLAN.md amendment A-2, NATIVE_INSTALL.md §Build notes for maintainers):

* `ubuntu-24.04` — the retained path, unchanged. The pinned Ubuntu 24.04 LXC template plus the
  Python 3.12 wheels produce Books-LXC.payload, Books-Ubuntu.payload and Prepare Books.html in
  dist/native. `build(vendor, archive)`, `app(tar, vendor)`, `control()` and `check_vendor(vendor)`
  keep their historical signatures and behavior, including the LXC template and the 24.04 units.
* `ubuntu-26.04` — the primary target the owner chose on 2026-12-19 and, under DEC-TECH-004, the
  sole target for a Books LXC template. With no template archive it is deb-only: no rootfs template
  is read, the Python 3.14 wheels are pinned by the canonical sibling lock
  `deploy/native/requirements-linux-amd64-py314.lock`, and the kit is written to its own output
  directory (`dist/native-26.04`, or any directory the operator names). When the pinned official
  Proxmox `ubuntu-26.04-standard_26.04-1_amd64.tar.zst` archive is supplied, the same lock and cp314
  gate build both formats into that same directory: the `Books-Ubuntu-26.04.payload` deb and a new
  `Books-LXC-26.04.payload` template. The deb data payload is still GNU tar and never carries the
  guest root filesystem; only the template payload does. An archive whose SHA-512 is not
  `TEMPLATE_26_SHA512` is refused before it is decompressed, and an existing payload is never
  overwritten.

`--target` selects which one runs; nothing is inferred from the host that happens to be building.
Both paths require the bundled wheels to be usable by that target's interpreter and by x86-64
Linux: a cp312 vendor is refused on 3.14, a cp314 vendor is refused on 3.12, and a wheel built for
another platform is refused on either. `app()`, `control()`, the units and the browser builder are
rendered from the same functions for both targets, with the target's OS gate in the package
scripts and in the page.

Both deb data payloads are written with `tarfile.GNU_FORMAT` (`DATA_FORMAT`). A real `dpkg -i` of a
PAX-format 26.04 deb failed with "unsupported PAX tar header type x": dpkg's own tar reader accepts
GNU long-name headers but refuses PAX extended headers, and the bundled lxml vendor carries exactly
one member past the 100-byte ustar name field — `opt/books/vendor/lxml/isoschematron/resources/xsl/
iso-schematron-xslt1/iso_schematron_skeleton_for_xslt1.xsl`, 108 characters. `dpkg -I`, `dpkg -R`
and a dry run never read the data payload this way, so they miss it; only installing does. The LXC
template payload keeps the format it has always used. `DEPENDENCIES.md` travels with both targets:
the reviewed package and license inventory is identical for the 3.12 and 3.14 wheel sets, and only
the platform intro line is rendered for the target.

Every payload names the artifact it writes (`payload(..., kind=...)`, default `"deb"`). Only the LXC
template payload embeds the guest root filesystem; a .deb data payload never carries a rootfs, because
a .deb installs onto the Ubuntu that is already running. The retained 24.04 .deb used to ship the whole
guest because the choice was made from whether the target had an LXC format at all, not from which
artifact was being produced. An unknown kind, an LXC payload for a deb-only target, or an LXC payload
with no guest source is refused before anything is written.

A build always checks and packages the target's own canonical reviewed pin file: the CLI has no lock
option, and the `lock=` keyword on `pinned_source` and `build_ubuntu26` is the test fixture's way of
supplying those same pins from a disposable directory. A supplied lock must name exactly the reviewed
package set, the same names at the same versions, or the build refuses before writing anything: no
build path may check arbitrary pins and package them.

Nothing here installs, downloads or runs anything, and nothing here claims that a platform works:
`release.json` still publishes `platform_claim: none` and no supported release pair
(M12_TICKETS.md 007 and its OPEN row). A 26.04 build is an offline packaging result until a real
guest is rehearsed.
"""
import argparse
import base64
import hashlib
from importlib import metadata
from io import BytesIO
from pathlib import Path
import json
import re
import sys
import tarfile
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OUT = ROOT / "dist/native"
OUT.mkdir(parents=True, exist_ok=True)
BASE_SHA512 = "45c2978e6b97fe292ada95fe06834276015e5739a594db4de2fdfd830fa0c37942e8ae118fc1e32ffd9154b3f9378b592738b668ea3957db41f2907b86f219de"
# The official Proxmox ubuntu-26.04-standard_26.04-1_amd64.tar.zst template the owner's 26.04 LXC
# kit is built from (DEC-TECH-004). A 26.04 template build refuses any archive that is not this one,
# before it is decompressed.
TEMPLATE_26_SHA512 = "d5607f124d01f8ddfebd8e7da34c0022fb2a464e1662ee1e39a13f5ed1bae08a7364c486247fbd9f69f26c710729884ee5047aadb89f33a40066cd5f0d9def88"
sys.path.insert(0, str(HERE))
import installation  # noqa: E402  (stdlib only)

# The native targets. `requirements` is the plain pinned list, `lock` the hash-pinned lock that
# travels in the payload; 26.04 has no plain list yet, so its sibling lock is canonical. `formats`
# is what a build produces with no template archive in hand: 24.04 always builds both, 26.04 is
# deb-only until its pinned template archive is supplied (see build_ubuntu26_template and
# with_template). `template_sha512` is the archive each target's LXC payload is built from.
TARGETS = {
    "ubuntu-24.04": {
        "os": "24.04", "python": "3.12", "cp": 312,
        "depends": "python3.12, libpython3.12-stdlib",
        "requirements": "requirements-linux-amd64.txt", "lock": "requirements-linux-amd64.lock",
        "payload": "Books-Ubuntu.payload", "lxc_payload": "Books-LXC.payload",
        "formats": ("deb", "lxc"), "output": OUT, "template_sha512": BASE_SHA512,
    },
    "ubuntu-26.04": {
        "os": "26.04", "python": "3.14", "cp": 314,
        "depends": "python3.14, libpython3.14-stdlib",
        "requirements": None, "lock": "requirements-linux-amd64-py314.lock",
        "payload": "Books-Ubuntu-26.04.payload", "lxc_payload": "Books-LXC-26.04.payload",
        "formats": ("deb",), "output": ROOT / "dist/native-26.04", "template_sha512": TEMPLATE_26_SHA512,
    },
}
LXC_OPTION = '<option value="lxc">Proxmox · New unprivileged LXC</option>'
LAUNCHER = ("server.py", "installation.py", "maintenance.py", "recovery.py", "migration_job.py",
            "return_service.py", "network_selection.py", "network_boot.py", "network_events.py", "service_boot.py",
            "issuer.py", "ca_recovery.py", "books_admin.py", "network_operator.py", "access_profile.py", "access_menu.py",
            "discovery.py", "tls_policy.py", "release.json")
PIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*==[A-Za-z0-9][A-Za-z0-9._+!-]*")
PLATFORM = re.compile(r"(?:manylinux_\d+_\d+|manylinux\d{4}|manylinux1|linux)_x86_64")
INTERPRETER = re.compile(r"python3\.\d+")
# The header format a Debian tar reader accepts for a .deb data payload: GNU long-name headers,
# never PAX extended headers (see the module docstring). Python's own tarfile default is PAX.
DATA_FORMAT = tarfile.GNU_FORMAT


def add(tar, name, data=b"", mode=0o644, link=None):
    if getattr(tar, "explicit_dirs", False):
        for parent in reversed(Path(name).parents):
            directory = parent.as_posix()
            if directory != "." and directory not in tar.created:
                tar.created.add(directory)
                info = tarfile.TarInfo(directory + "/")
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
    info = tarfile.TarInfo(name)
    info.size, info.mode = len(data), mode
    if link:
        info.type, info.linkname = tarfile.SYMTYPE, link
    elif name.endswith("/"):
        info.type = tarfile.DIRTYPE
    tar.addfile(info, BytesIO(data))


def target(name):
    """The named target, or a refusal that names what is available."""
    if name not in TARGETS:
        raise ValueError("Unknown target " + str(name) + ": build " + ", ".join(sorted(TARGETS)))
    return TARGETS[name]


def with_template(build_target):
    """A copy of a deb-only target widened so it also builds its LXC template payload. The canonical
    target stays deb-only: only a build handed the pinned template archive builds both formats, so
    `payload_name("lxc", TARGETS["ubuntu-26.04"])` still refuses while a template build's widened copy
    accepts it. A target that already builds an LXC payload (24.04) is returned unchanged; a target
    with no LXC payload name is refused."""
    if "lxc" in build_target["formats"]:
        return build_target
    if build_target["lxc_payload"] is None:
        raise ValueError("Ubuntu " + build_target["os"] + " builds no LXC template payload")
    widened = dict(build_target)
    widened["formats"] = tuple(build_target["formats"]) + ("lxc",)
    return widened


def pinned_requirements(path):
    """The `name==version` pins of a plain requirement list or a hash-pinned lock file. Lock
    continuations are joined; a pin that is not one token is a refusal, not a silent skip."""
    lines, pending = [], ""
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            pending += line[:-1].strip() + " "
            continue
        lines.append((pending + line).strip())
        pending = ""
    if pending:
        raise ValueError("Unterminated requirement line in " + str(path))
    pins = [token for line in lines for token in line.split() if "==" in token]
    if not pins or any(not PIN.fullmatch(pin) for pin in pins):
        raise ValueError("Unusable pinned requirement list: " + str(path))
    if len(pins) != len(set(pins)):
        raise ValueError("Duplicate pin in " + str(path))
    return pins


def reviewed_pins(build_target):
    """The reviewed package set this target's kit is built from: the plain pinned list for 24.04, the
    canonical hash-pinned 3.14 sibling lock for 26.04. A checkout that carries neither falls back to the
    reviewed 24.04 list, because the reviewed package and license inventory is the same set for both
    wheel sets (DEPENDENCIES.md); names and versions are checked either way."""
    name = build_target["requirements"] or build_target["lock"]
    if (HERE / name).is_file():
        return pinned_requirements(HERE / name)
    fallback = HERE / TARGETS["ubuntu-24.04"]["requirements"]
    if not fallback.is_file():
        raise ValueError("Missing the pinned " + build_target["os"] + " requirement file: deploy/native/"
                         + name)
    return pinned_requirements(fallback)


def pinned_source(build_target, lock=None):
    """The file that pins this target's package set: the plain list for 24.04, the canonical
    hash-pinned sibling lock for 26.04. A pin file this target needs is a refusal when it is absent,
    never a fallback.

    `lock` is the test fixture's only route to a lock outside `deploy/native`: the command line has no
    such option, so a build an operator runs always uses this target's canonical reviewed file. A
    supplied lock is checked against the reviewed set (reviewed_pins) and must name the same pins, so a
    fixture can prove the builder reads a lock without any build packaging an unreviewed package set. A
    lock that is not a file, is not a usable pin list, or names different names or versions is refused
    by name before anything is written."""
    reviewed_name = build_target["requirements"] or build_target["lock"]
    if not lock:
        if not (HERE / reviewed_name).is_file():
            raise ValueError("Missing the pinned " + build_target["os"] + " requirement file: deploy/native/"
                             + reviewed_name)
        return HERE / reviewed_name
    path = Path(lock)
    if not path.is_file():
        raise ValueError("Missing the pinned " + build_target["os"] + " lock: " + str(path))
    supplied = pinned_requirements(path)
    reviewed = reviewed_pins(build_target)
    if sorted(supplied) != sorted(reviewed):
        missing = sorted(set(reviewed) - set(supplied))
        extra = sorted(set(supplied) - set(reviewed))
        raise ValueError("Alternate lock " + str(path) + " does not match the reviewed Ubuntu "
                         + build_target["os"] + " package set in deploy/native/" + reviewed_name + ":"
                         + (" missing " + ", ".join(missing) if missing else "")
                         + ("; extra " + ", ".join(extra) if extra else ""))
    return path


def check_vendor(vendor, requirements=None):
    """Historical check: the pinned Linux requirement list is exactly this vendor set. With a
    `requirements` path it checks that file instead, which is how a target's own lock is enforced."""
    versions = {d.name + "==" + d.version for d in metadata.distributions(path=[str(vendor)])}
    expected = set(pinned_requirements(HERE / "requirements-linux-amd64.txt"
                                      if requirements is None else requirements))
    if versions != expected:
        raise ValueError("Unexpected Linux package set")


def wheel_tags(vendor):
    """Each bundled distribution's declared wheel tags, read from its own .dist-info/WHEEL."""
    tags = {}
    for info in sorted(Path(vendor).glob("*.dist-info")):
        wheel = info / "WHEEL"
        name = info.name[: -len(".dist-info")]
        if not wheel.is_file():
            tags[name] = set()
            continue
        tags[name] = {line.split(":", 1)[1].strip() for line in
                      wheel.read_text(encoding="utf-8", errors="replace").splitlines()
                      if line.split(":", 1)[0].strip().lower() == "tag"}
    return tags


def wheel_is_compatible(tag, build_target):
    """One wheel tag against one target: x86-64 Linux (glibc manylinux or linux), and an
    interpreter that target's CPython can actually import — an exact cp tag, an abi3 tag at or
    below the target, or a pure py3 wheel. A musllinux or Windows wheel is not refused here
    because it looks wrong, but because a glibc Ubuntu guest cannot import it."""
    parts = tag.split("-")
    if len(parts) != 3:
        return False
    interpreter, abi, platform = parts
    if platform != "any" and not PLATFORM.fullmatch(platform):
        return False
    if "py3" in interpreter.split("."):
        return abi == "none"
    match = re.fullmatch(r"cp(\d{2,3})", interpreter)
    if not match:
        return False
    version = int(match.group(1))
    if abi == "abi3":
        return version <= build_target["cp"]
    return abi == interpreter and version == build_target["cp"]


def check_wheels(vendor, build_target, require=True):
    """Every bundled wheel must be usable on this target. A vendor built for another CPython is
    refused here, not repaired later: a cp312 extension cannot be imported by 3.14 and a cp314
    extension cannot be imported by 3.12. `require=False` is the retained 24.04 tolerance for a
    vendor that predates this metadata; a 26.04 build always requires it."""
    tags = wheel_tags(vendor)
    refused = []
    for name, found in sorted(tags.items()):
        if not found:
            if require:
                refused.append(name + ": no wheel tag declared")
            continue
        if not any(wheel_is_compatible(tag, build_target) for tag in found):
            refused.append(name + ": " + ", ".join(sorted(found)))
    if refused:
        raise ValueError("Vendor wheels are not usable on Ubuntu " + build_target["os"]
                         + " / Python " + build_target["python"] + ": " + "; ".join(refused))
    return sorted(tags)


def release_manifest():
    """The packaged release manifest, checked against the migrations that are
    actually in this source tree (M12-001). No development upgrade sources."""
    manifest = installation.load_manifest(HERE / "release.json")
    actual = installation.migrations_in(ROOT / "core" / "migrations")
    if manifest["migrations"] != actual:
        raise ValueError("release.json does not match core/migrations")
    return manifest


DEPENDENCY_PLATFORM = "Ubuntu 24.04 · CPython 3.12 · x86-64."


def dependencies_bytes(build_target):
    """The dependency and license inventory as the payload carries it. The reviewed inventory is
    the same package set for both wheel sets, so it travels with each target with only the platform
    intro line rendered for that target. The retained 24.04 bytes are returned untouched; a file
    that names some other platform is a refusal rather than a guess."""
    data = (HERE / "DEPENDENCIES.md").read_bytes()
    if build_target["os"] == "24.04" and build_target["python"] == "3.12":
        return data
    if data.count(DEPENDENCY_PLATFORM.encode("utf-8")) != 1:
        raise ValueError("DEPENDENCIES.md does not name exactly one platform line")
    wanted = ("Ubuntu " + build_target["os"] + " · CPython " + build_target["python"]
              + " · x86-64.").encode("utf-8")
    return data.replace(DEPENDENCY_PLATFORM.encode("utf-8"), wanted)


def operator_files(build_target, pin_file=None):
    """(member name, packaged bytes) for the operator files this target's payload carries beside the
    application. Both targets carry DEPENDENCIES.md with their own platform line. 24.04 keeps the
    list it has always carried; 26.04 carries the lock it was actually checked against and no 3.12
    requirement file."""
    files = [(name, (HERE / name).read_bytes()) for name in LAUNCHER]
    if build_target["requirements"]:
        files += [(build_target["requirements"], (HERE / build_target["requirements"]).read_bytes()),
                  (build_target["lock"], (HERE / build_target["lock"]).read_bytes()),
                  ("DEPENDENCIES.md", dependencies_bytes(build_target))]
    else:
        pin = Path(pin_file) if pin_file else HERE / build_target["lock"]
        files += [(pin.name, pin.read_bytes()),
                  ("DEPENDENCIES.md", dependencies_bytes(build_target))]
    return files


def unit_bytes(name, build_target):
    """The packaged unit text with the interpreter this target's Python names. The checked-in
    units name 3.12; anything else they name is a refusal rather than a guess."""
    data = (HERE / name).read_bytes().replace(b"\r\n", b"\n")
    named = set(INTERPRETER.findall(data.decode("utf-8", "replace")))
    unexpected = named - {"python3.12"}
    if unexpected:
        raise ValueError(name + " names an unexpected interpreter: " + ", ".join(sorted(unexpected)))
    wanted = "python" + build_target["python"]
    return data.replace(b"python3.12", wanted.encode("ascii")) if wanted != "python3.12" else data


def app(tar, vendor, build_target=None, pin_file=None):
    build_target = build_target or TARGETS["ubuntu-24.04"]
    add(tar, "opt/books/LICENSE", (ROOT / "LICENSE").read_bytes())
    for folder, suffixes in (("core", {".py"}), ("config", {".py"}),
                             ("templates", {".html", ".js", ".css"}),
                             ("docs/manuals", {".md"})):
        for file in sorted((ROOT / folder).rglob("*")):
            if file.suffix not in suffixes or file.name.startswith("tests"):
                continue
            if file.is_symlink() or not file.resolve().is_relative_to(ROOT):
                raise ValueError(file)
            add(tar, "opt/books/" + file.relative_to(ROOT).as_posix(), file.read_bytes())
    for file in sorted(vendor.rglob("*")):
        relative = file.relative_to(vendor)
        if not file.is_file() or relative.parts[0] == "bin" or "__pycache__" in relative.parts:
            continue
        if file.is_symlink():
            raise ValueError(file)
        # Omit optional demo fonts. Retain Bitstream Vera with its notice.
        if relative.parts[:2] == ("reportlab", "fonts") and not file.name.startswith(("Vera", "bitstream-")):
            continue
        add(tar, "opt/books/vendor/" + relative.as_posix(), file.read_bytes())
    for name, data in operator_files(build_target, pin_file):
        add(tar, "opt/books/" + name, data)
    add(tar, "usr/lib/sysusers.d/books.conf", b'u books - "Books service" /var/lib/books /usr/sbin/nologin\n')
    for unit in ("books.service", "books-init.service", "books-identity.service",
                 "books-reminders.timer", "books-reminders.service",
                 "books-network-refresh.timer", "books-network-refresh.service",
                 "books-operator.socket", "books-operator@.service", "books-discovery.service"):
        add(tar, "etc/systemd/system/" + unit, unit_bytes(unit, build_target))


FRESH = """for path in /etc/books /opt/books /var/lib/books /var/lib/books-init /var/lib/books-ca /var/lib/books-network; do
    if [ -e "$path" ] || [ -L "$path" ]; then echo "Fresh installations only: $path already exists" >&2; exit 1; fi
done
if getent passwd books >/dev/null || getent group books >/dev/null; then exit 1; fi
"""


def deb_version():
    version = release_manifest()["app_version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-rc[0-9]+)?", version):
        raise ValueError("Expected a numeric Books version with an optional -rc suffix")
    return version.replace("-rc", "~rc")


def control(build_target=None):
    """Debian ar prefix. The browser appends personalized data.tar.gz. The preinst names the one
    Ubuntu release this package was built for, so a 26.04 package cannot be installed on 24.04
    or the reverse."""
    build_target = build_target or TARGETS["ubuntu-24.04"]
    stream = BytesIO()
    with tarfile.open(mode="w:gz", fileobj=stream) as tar:
        add(tar, "control", (
            f"Package: books-preview\nVersion: {deb_version()}\nArchitecture: amd64\n"
            "Maintainer: Books local administrator <admin@example.invalid>\n"
            "Depends: " + build_target["depends"] + ", systemd, ca-certificates, iproute2\n"
            "Description: Books private installation preview for Ubuntu " + build_target["os"] + "\n"
        ).encode("utf-8"))
        add(tar, "preinst", ('#!/bin/sh\nset -eu\n. /etc/os-release\n'
                            '[ "$ID:$VERSION_ID" = ubuntu:' + build_target["os"] + ' ] || exit 1\n'
                            + FRESH).encode("utf-8"), 0o755)
        postinst = b"""#!/bin/sh
set -eu
systemd-sysusers /usr/lib/sysusers.d/books.conf
systemctl daemon-reload
"""
        if build_target["os"] == "26.04":
            # Scope the opt-in to the package invocation. Regular boot units
            # never carry this flag or inherit a persistent lab configuration.
            postinst += b"""case "${BOOKS_LAB_DATA:-0}" in
  0) ;;
  1)
    systemd-run --wait --collect --uid=books --gid=books \
      -p 'StateDirectory=books books-init' -p StateDirectoryMode=0700 \
      -p NoNewPrivileges=yes -p PrivateTmp=yes -p ProtectHome=yes -p ProtectSystem=strict \
      /usr/bin/python3.14 -I -B -S /opt/books/server.py new --lab-data
    ;;
  *) echo "BOOKS_LAB_DATA must be 0 or 1" >&2; exit 1 ;;
esac
"""
        add(tar, "postinst", postinst + b"""
systemctl enable books-init.service books.service books-reminders.timer books-network-refresh.timer books-operator.socket
systemctl start books-init.service
# A pending lease can fail the first ExecStartPre. Let systemd retry it
# without stranding the Debian package in a partially configured state.
systemctl --no-block start books.service
systemctl start books-reminders.timer books-network-refresh.timer books-operator.socket
echo "Books startup requested. Check the guest console or sudo journalctl -u books -e for network status."
""", 0o755)
        add(tar, "prerm", b"""#!/bin/sh
set -eu
systemctl disable --now books-operator.socket books-network-refresh.timer books-reminders.timer books.service books-init.service
systemctl stop books-network-refresh.service books-reminders.service
""", 0o755)
    result = b"!<arch>\n"
    for name, data in (("debian-binary", b"2.0\n"), ("control.tar.gz", stream.getvalue())):
        result += f"{name + '/':16}{0:<12}{0:<6}{0:<6}{'100644':8}{len(data):<10}\x60\n".encode()
        result += data + b"\n" * (len(data) % 2)
    return base64.b64encode(result).decode()


def guest(tar, source):
    # Preserve owners, modes, links and extended attributes from the official guest.
    with tarfile.open(source, "r:") as original:
        for item in original:
            name = item.name.removeprefix("./")
            if name.startswith("etc/ssh/ssh_host_") or name in {
                    "etc/machine-id", "var/lib/dbus/machine-id", "var/lib/systemd/random-seed",
                    "etc/ssl/private/ssl-cert-snakeoil.key", "etc/ssl/certs/ssl-cert-snakeoil.pem"}:
                continue
            if name.startswith(("etc/books/", "opt/books/", "var/lib/books/")):
                raise ValueError("Base is not a blank image")
            tar.addfile(item, original.extractfile(item) if item.isfile() else None)
    add(tar, "etc/machine-id", mode=0o444)
    add(tar, "var/lib/dbus/machine-id", link="/etc/machine-id", mode=0o777)
    add(tar, "etc/systemd/system/ssh.service.d/books-keys.conf",
        b"[Service]\nExecStartPre=\nExecStartPre=/usr/bin/ssh-keygen -A\nExecStartPre=/usr/sbin/sshd -t\n")
    for wanted, unit in (("multi-user", "books.service"), ("multi-user", "books-init.service"),
                         ("timers", "books-reminders.timer"), ("timers", "books-network-refresh.timer"),
                         ("sockets", "books-operator.socket")):
        add(tar, f"etc/systemd/system/{wanted}.target.wants/{unit}", link="../" + unit, mode=0o777)


def require_kind(kind, build_target):
    """The artifact kind is explicit: one of the kinds this target actually builds."""
    if kind not in build_target["formats"]:
        raise ValueError("Ubuntu " + build_target["os"] + " builds no " + str(kind) + " payload: build "
                         + ", ".join(build_target["formats"]))


def payload(tar, build_target, vendor, source=None, pin_file=None, kind="deb"):
    """Only an explicitly selected LXC artifact may carry the guest filesystem."""
    require_kind(kind, build_target)
    if kind == "lxc":
        if source is None:
            raise ValueError("The Ubuntu " + build_target["os"] + " LXC payload needs the guest rootfs: "
                             "no template archive was supplied")
        guest(tar, source)
    else:
        tar.explicit_dirs = True
        tar.created = {"etc", "etc/books"}
    app(tar, vendor, build_target, pin_file)


def payload_name(kind, build_target):
    require_kind(kind, build_target)
    return build_target["payload"] if kind == "deb" else build_target["lxc_payload"]


def deb_payload_writer(path):
    """Open one deb data payload for writing. Every .deb data payload this builder produces — on
    both Ubuntu targets — goes through here in GNU_FORMAT so the payload installs on a real guest;
    the LXC template payload keeps its own historical call."""
    return tarfile.open(str(path), "w:gz", compresslevel=2, format=DATA_FORMAT)


def check_template(archive, build_target):
    """Refuse a template archive whose SHA-512 is not this target's pinned `template_sha512`, before
    any guest is decompressed from it. A mismatched template is a packaging refusal, not a failed
    unpack: nothing is written and no root filesystem is ever read from it."""
    with Path(archive).open("rb") as fp:
        if hashlib.file_digest(fp, "sha512").hexdigest() != build_target["template_sha512"]:
            raise ValueError("Ubuntu template checksum mismatch")


def assemble_kit(vendor, build_target, source, manifest, out, pin_file=None):
    """Write every artifact this target's formats name from a vendor already checked against this
    target's lock and cp gate, and — for an LXC kind — a guest rootfs already decompressed from a
    template archive already checked against `template_sha512`. Each artifact uses the writer its kind
    needs: a .deb data payload uses the GNU writer and never carries the guest, the LXC template
    payload keeps its historical writer and does. Renders the browser builder for exactly the formats
    built and returns the (kind, name, digest, bytes) list with the rendered page."""
    out.mkdir(parents=True, exist_ok=True)
    payloads = []
    for kind in build_target["formats"]:
        dest = out / payload_name(kind, build_target)
        writer = deb_payload_writer(dest) if kind == "deb" else tarfile.open(dest, "w:gz", compresslevel=2)
        with writer as tar:
            payload(tar, build_target, vendor, source, pin_file=pin_file, kind=kind)
        payloads.append((kind, dest.name, hashlib.sha256(dest.read_bytes()).hexdigest(), dest.stat().st_size))
        print(dest.name, payloads[-1][2], flush=True)
    html = render_html(build_target, [(k, n, d) for k, n, d, _ in payloads], manifest, out)
    return payloads, html


def render_html(build_target, payloads, manifest, out):
    """Render the browser builder for one target: its control block with its OS gate, its release
    name, and only the payload formats that target actually builds. Offer
    Proxmox only when this kit includes the matching guest payload."""
    formats = {kind: [name, digest] for kind, name, digest in payloads}
    html = (HERE / "prepare.html").read_text(encoding="utf-8")
    html = html.replace("__CONTROL__", control(build_target))
    html = html.replace("__RELEASE__", manifest["release"])
    html = html.replace("__DEB_VERSION__", deb_version())
    html = html.replace("__OS__", build_target["os"])
    html = html.replace("__FORMATS__", json.dumps(formats))
    html = html.replace("__LXC_OPTION__", LXC_OPTION if "lxc" in formats else "")
    leftover = sorted(set(re.findall(r"__[A-Z][A-Z0-9_]*__", html)))
    if leftover:
        raise ValueError("Unrendered builder placeholders: " + ", ".join(leftover))
    # newline="" keeps the file's bytes identical to the string whose SHA-256 the manifest pins.
    (out / "Prepare Books.html").write_text(html, encoding="utf-8", newline="")
    return html


def write_manifest(out, manifest, html, artifacts, build_target=None, pin_file=None):
    """Release artifact: checksums and the supported-starting-version statement
    that travels with the package (UPGRADE_ROADMAP.md §Owner experience). A second target also
    records which target this kit is, so a kit is never identified by its directory alone, and names
    the pin file this build actually checked and packaged."""
    artifact = {key: manifest[key] for key in
                ("release", "status", "lineage", "source_commit", "source_tag", "app_version",
                 "platform_claim", "migration_app", "migration_head", "supported_sources",
                 "supported_sources_status", "notes")}
    if build_target is not None and build_target is not TARGETS["ubuntu-24.04"]:
        artifact["target"] = {"os": build_target["os"], "python": build_target["python"],
                              "wheel_gate": "cp" + str(build_target["cp"]),
                              "lock": Path(pin_file).name if pin_file else build_target["lock"],
                              "formats": list(build_target["formats"])}
    artifact["artifacts"] = [{"name": "Prepare Books.html",
                              "sha256": hashlib.sha256(html.encode("utf-8")).hexdigest()}] + artifacts
    (out / "manifest.json").write_text(json.dumps(artifact, indent=2) + "\n", encoding="utf-8")
    print("manifest.json", manifest["release"], manifest["migration_head"], flush=True)
    return artifact


def build(vendor, archive, build_target=None, out=None):
    """The retained Ubuntu 24.04 kit: the pinned LXC template and the deb payload. `build(vendor,
    archive)` behaves exactly as it did before; `--target` and `--out` are additive."""
    build_target = build_target or TARGETS["ubuntu-24.04"]
    if "lxc" not in build_target["formats"]:
        raise ValueError("Ubuntu " + build_target["os"] + " builds are deb-only: no template is read")
    check_vendor(vendor)
    check_wheels(vendor, build_target, require=False)  # a vendor built for another CPython is refused
    manifest = release_manifest()
    check_template(archive, build_target)  # the pinned template is refused before it is decompressed
    import zstandard
    out = Path(out) if out else Path(build_target["output"])
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "guest.tar"
        with archive.open("rb") as data, source.open("wb") as stream:
            zstandard.ZstdDecompressor().copy_stream(data, stream)
        payloads, html = assemble_kit(vendor, build_target, source, manifest, out)
    write_manifest(out, manifest, html,
                   [{"name": name, "sha256": digest, "bytes": size} for _, name, digest, size in payloads])


def build_ubuntu26(vendor, build_target=None, out=None, lock=None):
    """The Ubuntu 26.04 kit: deb-only, built from a local vendor directory and the canonical
    3.14 lock, with no rootfs template read at all. Refuses before writing anything. `lock` is the
    test fixture's route only (see pinned_source): a command-line build never passes it and always
    checks and packages this target's canonical reviewed lock."""
    build_target = build_target or TARGETS["ubuntu-26.04"]
    if "lxc" in build_target["formats"]:
        raise ValueError("build_ubuntu26 packages deb-only targets")
    requirements = pinned_source(build_target, lock)
    check_vendor(vendor, requirements)
    check_wheels(vendor, build_target)
    manifest = release_manifest()
    out = Path(out) if out else Path(build_target["output"])
    dest = out / build_target["payload"]
    if dest.exists():
        raise ValueError("Refusing to overwrite an existing payload: " + str(dest))
    out.mkdir(parents=True, exist_ok=True)
    with deb_payload_writer(dest) as tar:
        payload(tar, build_target, vendor, pin_file=requirements, kind="deb")
    payloads = [("deb", dest.name, hashlib.sha256(dest.read_bytes()).hexdigest(), dest.stat().st_size)]
    print(dest.name, payloads[0][2], flush=True)
    html = render_html(build_target, [(k, n, d) for k, n, d, _ in payloads], manifest, out)
    write_manifest(out, manifest, html,
                   [{"name": name, "sha256": digest, "bytes": size} for _, name, digest, size in payloads],
                   build_target, pin_file=requirements)
    return dest


def build_ubuntu26_template(vendor, archive, build_target=None, out=None, lock=None):
    """The Ubuntu 26.04 kit built WITH its LXC template: the same canonical 3.14 lock and cp gate as
    the deb-only build, plus the pinned official Proxmox template payload, into the same output
    directory. It produces both the `Books-Ubuntu-26.04.payload` deb and a new
    `Books-LXC-26.04.payload` template. The deb data payload is GNU tar and never carries the guest;
    only the template payload does. A target this builder does not serve, a missing archive, a
    mismatched template and an existing payload are all refused before anything is written — the
    template checksum is checked before the archive is decompressed, and both payload destinations are
    checked before the output directory is created. `lock` is the test fixture's route only (see
    pinned_source): a command-line build never passes it and always checks and packages this target's
    canonical reviewed lock."""
    build_target = build_target or TARGETS["ubuntu-26.04"]
    if "lxc" in build_target["formats"]:
        raise ValueError("build_ubuntu26_template packages deb-only targets: Ubuntu " + build_target["os"])
    if build_target["lxc_payload"] is None:
        raise ValueError("Ubuntu " + build_target["os"] + " builds no LXC template payload")
    if archive is None:
        raise ValueError("The Ubuntu " + build_target["os"] + " template build needs the pinned template archive")
    requirements = pinned_source(build_target, lock)
    check_vendor(vendor, requirements)
    check_wheels(vendor, build_target)
    manifest = release_manifest()
    check_template(archive, build_target)  # refused before any guest is decompressed from the archive
    build_target = with_template(build_target)  # now build both the deb and the template payload
    out = Path(out) if out else Path(build_target["output"])
    for kind in build_target["formats"]:
        dest = out / payload_name(kind, build_target)
        if dest.exists():
            raise ValueError("Refusing to overwrite an existing payload: " + str(dest))
    import zstandard
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "guest.tar"
        with archive.open("rb") as data, source.open("wb") as stream:
            zstandard.ZstdDecompressor().copy_stream(data, stream)
        payloads, html = assemble_kit(vendor, build_target, source, manifest, out, pin_file=requirements)
    write_manifest(out, manifest, html,
                   [{"name": name, "sha256": digest, "bytes": size} for _, name, digest, size in payloads],
                   build_target, pin_file=requirements)
    return out


def parse_arguments(argv):
    """The operator's command line. There is deliberately no lock option: a build run here always uses
    the selected target's own canonical reviewed pin file, and `--target` is refused when it names a
    target this builder does not have."""
    parser = argparse.ArgumentParser(description="Build one native Books kit for one named target.")
    parser.add_argument("--target", choices=sorted(TARGETS), default="ubuntu-24.04")
    parser.add_argument("vendor", type=Path, help="the approved vendor directory for this target")
    parser.add_argument("archive", nargs="?", type=Path,
                        help="the pinned Ubuntu LXC template archive: required for Ubuntu 24.04; "
                             "optional for Ubuntu 26.04, where it also builds the Books-LXC-26.04.payload template")
    parser.add_argument("--out", type=Path, help="output directory (default: this target's own)")
    arguments = parser.parse_args(argv)
    build_target = target(arguments.target)
    if "lxc" in build_target["formats"] and arguments.archive is None:
        parser.error("Ubuntu " + build_target["os"] + " builds need the pinned LXC template archive")
    if "lxc" not in build_target["formats"] and arguments.archive is not None and build_target["lxc_payload"] is None:
        parser.error("Ubuntu " + build_target["os"] + " builds are deb-only: no template is accepted")
    return arguments


if __name__ == "__main__":
    arguments = parse_arguments(sys.argv[1:])
    selected = target(arguments.target)
    if "lxc" in selected["formats"]:
        build(arguments.vendor, arguments.archive, build_target=selected, out=arguments.out)
    elif arguments.archive is not None:
        build_ubuntu26_template(arguments.vendor, arguments.archive, build_target=selected, out=arguments.out)
    else:
        build_ubuntu26(arguments.vendor, build_target=selected, out=arguments.out)
