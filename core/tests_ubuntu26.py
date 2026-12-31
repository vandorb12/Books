"""M12-007 follow-up · the separate native Ubuntu 26.04 amd64 build path: deb-only, plus the
optional Ubuntu 26.04 LXC template build DEC-TECH-004 (LOCKED) adds.

Contract: `DECISIONS.md` `DEC-TECH-003` (LOCKED, 2026-12-19) and `M0_TECHNICAL_PLAN.md`
amendment **A-2** (owner answer): Ubuntu 26.04 LTS amd64 with Python 3.14 is the primary native
installation target, Ubuntu 24.04 with Python 3.12 is retained, the matching binary dependencies
are packaged **separately**, and each platform is verified independently; the amendment changes
the runtime target only, so the release and recovery gates still apply. `M0_TECHNICAL_PLAN.md`
A-1's `>=3.12,<3.14` application range is superseded on the range only (3.12-3.14).
`DECISIONS.md` `DEC-TECH-004` (LOCKED) makes Ubuntu 26.04 LTS amd64 the sole native support target
and the only target for a Books LXC template, retaining Ubuntu 24.04 as compatibility evidence only.
`NATIVE_INSTALL.md` §Build notes for maintainers (an empty vendor folder, a reviewed clean source
tree, the pinned lock, the release manifest checked against `core/migrations`, the browser builder
and the artifact manifest). `M12_TICKETS.md` 007 ("offline packaging checks", "No platform claim
by analogy") and its OPEN row.

What this module proves offline, on a Windows host, with no vendor wheels and no Linux guest:

* the two native targets are named, kept apart, and selected explicitly (nothing is inferred
  from the machine that happens to be building);
* the retained 24.04 path is unchanged — `build(vendor, archive)`, `app(tar, vendor)`,
  `control()`, `check_vendor(vendor)`, the LXC template, the 3.12 units, the 24.04 OS gate and the
  24.04 requirement files are what they were;
* a vendor is refused when its declared wheels cannot be imported by the target interpreter
  (cp312 on 3.14, cp314 on 3.12) or by a glibc x86-64 guest, and accepted when they can
  (exact cp, abi3 at or below the target, pure py3);
* the 26.04 kit is deb-only, built from a local vendor into its own output directory with no
  rootfs template read at all, carrying the 3.14 units, the lock it was checked against as its
  canonical lock, the dependency/license inventory rendered for 3.14 — identical to the 24.04
  inventory except its platform intro line — and a browser builder that offers no Proxmox
  template option and carries the 26.04 gate;
* under DEC-TECH-004 the 26.04 target is the sole target for a Books LXC template: with the pinned
  official Proxmox `ubuntu-26.04-standard_26.04-1_amd64.tar.zst` archive supplied,
  `build_ubuntu26_template` builds both the `Books-Ubuntu-26.04.payload` deb and a new
  `Books-LXC-26.04.payload` template into the same directory using the same 3.14 lock and cp gate —
  the deb still GNU tar and never carrying the guest, only the template payload doing so — the
  manifest and page name both formats, an archive whose SHA-512 is not the pinned `TEMPLATE_26_SHA512`
  is refused before it is decompressed, and an existing payload is never overwritten; with no archive
  the deb-only path above is unchanged. The canonical 26.04 target stays deb-only, so
  `payload_name("lxc", ...)` still refuses it: only a build handed the archive widens it through
  `with_template`. The real template is never read and no zstd stream is decompressed here, so the
  both-format packaging is exercised through `assemble_kit` and every refusal is one that happens
  before any archive is decompressed;
* a build never checks an arbitrary package set: the command line has no lock option at all, the
  `lock=` keyword is the fixture route only, and a supplied lock must name exactly the reviewed
  names at the reviewed versions. A lock that is absent, unreadable as a pin list, drops a reviewed
  pin or shifts a version is refused by name before any output directory exists, and the built
  manifest names the lock the kit actually carries;
* both targets' deb data payloads are written in `tarfile.GNU_FORMAT`: read block by block the way
  a Debian tar reader reads one, the payload carries no PAX extended header, the 108-character
  vendor member the real lxml tree forces past the 100-byte ustar name field survives with its
  full name, and the unit paths are preserved. This is the failure a real `dpkg -i` of the
  browser-built 26.04 deb hit ("unsupported PAX tar header type x"); `dpkg -I`, `dpkg -R` and a
  dry run never parse the data payload that way and miss it. The LXC template payload is unchanged;
* each payload names the artifact it writes: only the LXC template payload embeds the guest root
  filesystem, a .deb data payload never does (the retained 24.04 .deb used to carry the whole guest),
  a caller that names no kind gets the safe deb, and an unknown kind, an LXC payload for a deb-only
  target or an LXC payload with no guest source is refused. Both .deb payloads declare their
  directories;
* a refusal writes nothing, `dist/` is never written, and the packaged manifest still claims no
  platform and no supported release pair.

Synthetic disposable fixtures only. Every vendor, lock, payload, page and manifest here is created
in a temporary directory and deleted afterwards. No wheel is downloaded or installed, no Linux
guest or container is contacted, no package is built by a package manager, nothing is served, and
`dist/` is read only (its file listing is compared before and after a build to prove it is
untouched). The wheel metadata in the fixtures is fixture-shaped: it mirrors the tag shape the
published 24.04 vendor really declares, and the lock digests are hashes of the pin text, not real
wheel digests. Nothing here is Ubuntu 26.04 support: `deploy/native/release.json` is unchanged and
publishes `platform_claim: none` and an empty `supported_sources`, and no real 26.04 guest has been
rehearsed (M12_TICKETS.md OPEN row).
"""
import base64
import contextlib
import gzip
import hashlib
import inspect
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "deploy" / "native"
DIST = ROOT / "dist"
if str(NATIVE) not in sys.path:
    sys.path.append(str(NATIVE))  # appended, so the repository packages win

import build  # noqa: E402  (imported, never its 24.04 template entry point)

from core.tests_m12_006 import approved_vendor_fixture  # noqa: E402
from core.tests_m12_007 import source_repository, tree_app_members  # noqa: E402

TARGET_24 = build.TARGETS["ubuntu-24.04"]
TARGET_26 = build.TARGETS["ubuntu-26.04"]
REQUIREMENTS = NATIVE / "requirements-linux-amd64.txt"
LOCK_312 = NATIVE / "requirements-linux-amd64.lock"
LOCK_314 = NATIVE / "requirements-linux-amd64-py314.lock"
TIMEOUT = 120
# The distributions in this pinned set whose published 24.04 wheels are compiled for one CPython.
# The rest declare only pure-python tags. This is the fixture's shape, copied from what the
# published vendor actually declares, not a claim about any 3.14 wheel.
COMPILED = frozenset({"aiohttp", "cffi", "charset-normalizer", "cryptography", "frozenlist",
                      "lxml", "multidict", "pillow", "propcache", "python-bidi", "yarl"})
# The one member of the real vendor tree whose payload path exceeds the 100-byte ustar name
# field: the bundled lxml isoschematron XSL, exactly 108 characters as a payload member. The
# fixture carries the same path with fixture bytes, so a payload built here has the same shape.
LONG_MEMBER = ("opt/books/vendor/lxml/isoschematron/resources/xsl/iso-schematron-xslt1/"
               "iso_schematron_skeleton_for_xslt1.xsl")
LONG_BYTES = b'<xsl:stylesheet version="1.0"/>\n'
# A stand-in for one ordinary rootfs member of the pinned template. It never reads or ships the real
# template; it only proves which artifact a payload writes: this file belongs in the LXC tar and must
# never appear in a .deb data payload.
GUEST_SENTINEL = "bin/books-guest-sentinel"
GUEST_BYTES = b"guest root filesystem only\n"
GUEST_ROOTFS = ((GUEST_SENTINEL, GUEST_BYTES), ("etc/hostname", b"guest\n"),
                ("usr/lib/os-release", b'ID="ubuntu"\nVERSION_ID="24.04"\n'))


def synthetic_guest(path):
    """A synthetic guest root filesystem in the shape `build.guest()` reads."""
    with tarfile.open(str(path), "w") as guest:
        for name, data in GUEST_ROOTFS:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            guest.addfile(info, io.BytesIO(data))
    return Path(path)


def write_payload(path, build_target, vendor, source=None, kind="deb", pin_file=None):
    """Write one named artifact the way the build loop does: the GNU writer for a .deb, the retained
    historical call for the LXC template."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    writer = build.deb_payload_writer(path) if kind == "deb" else tarfile.open(str(path), "w:gz", compresslevel=2)
    with writer as tar:
        build.payload(tar, build_target, vendor, source, pin_file=pin_file, kind=kind)
    return Path(path)


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def sha512(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha512").hexdigest()


def wheel_vendor(root, pins, cp, *, wheelless=(), platform="manylinux_2_17_x86_64", override=None):
    """A vendor directory whose distribution set is exactly `pins` and whose wheel metadata says
    it was built for CPython `cp`. No wheel bytes are present: the gate reads what each installed
    distribution declares in its own `.dist-info/WHEEL`, which is what a real vendor declares too."""
    root = Path(root)
    root.mkdir(mode=0o700)
    for pin in pins:
        name, version = pin.split("==")
        info = root / (name + "-" + version + ".dist-info")
        info.mkdir(mode=0o700)
        (info / "METADATA").write_text("Metadata-Version: 2.1\nName: " + name + "\nVersion: "
                                       + version + "\n", encoding="utf-8")
        (info / "RECORD").write_text("", encoding="utf-8")
        if name in wheelless:
            continue
        tags = (override or {}).get(name)
        if tags is None:
            if name not in COMPILED:
                tags = ["py3-none-any"]
            elif name == "cryptography":
                tags = ["cp311-abi3-manylinux_2_34_x86_64"]  # as the published vendor declares it
            else:
                tags = ["cp%d-cp%d-%s" % (cp, cp, platform)]
        (info / "WHEEL").write_text("Wheel-Version: 1.0\nGenerator: books synthetic fixture\n"
                                    "Root-Is-Purelib: " + ("false" if name in COMPILED else "true") + "\n"
                                    + "".join("Tag: " + tag + "\n" for tag in tags), encoding="utf-8")
    (root / "django").mkdir(mode=0o700)
    (root / "django" / "__init__.py").write_text("", encoding="utf-8")
    deep = root.joinpath(*LONG_MEMBER.split("/")[3:])  # the vendor-relative part of the member name
    deep.parent.mkdir(parents=True, exist_ok=True)
    deep.write_bytes(LONG_BYTES)
    return root


def lock_fixture(root, pins):
    """A lock file in the canonical shape (`name==version --hash=sha256:...`). The digests hash
    the pin text: they pin nothing real, they only prove the builder reads this shape."""
    path = Path(root)
    lines = [pin + " --hash=sha256:" + hashlib.sha256(pin.encode("utf-8")).hexdigest() for pin in pins]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def ar_members(blob):
    """Split a Debian ar prefix the way build.py and the browser builder frame it: 60-byte headers,
    decimal sizes, a newline pad after an odd member, and a trailing '/' on each member name."""
    raw = base64.b64decode(blob) if isinstance(blob, str) else blob
    if raw[:8] != b"!<arch>\n":
        raise AssertionError("not a Debian ar prefix")
    members, position = {}, 8
    while position < len(raw):
        header = raw[position:position + 60]
        name = header[0:16].decode("utf-8").strip().rstrip("/")
        size = int(header[48:58].decode("ascii"), 10)
        members[name] = raw[position + 60:position + 60 + size]
        position += 60 + size + (size % 2)
    if position != len(raw):
        raise AssertionError("the ar prefix does not end on a member boundary")
    return members


def control_texts(build_target):
    """The Debian control scripts one target's package carries."""
    parts = ar_members(build.control(build_target))
    texts = {}
    with tarfile.open(fileobj=io.BytesIO(parts["control.tar.gz"])) as tar:
        for member in tar:
            stream = tar.extractfile(member)
            texts[member.name] = stream.read().decode("utf-8") if stream is not None else ""
    return texts


def payload_members(path):
    """Every member of a payload archive, with its bytes."""
    members = {}
    with tarfile.open(str(path), "r:*") as tar:
        for member in tar:
            stream = tar.extractfile(member)
            members[member.name] = stream.read() if stream is not None else None
    return members


def regular_members(path):
    """The regular files of a payload, with their bytes. A guest payload carries an absolute link
    (`var/lib/dbus/machine-id` -> `/etc/machine-id`) whose target no payload reader can resolve."""
    members = {}
    with tarfile.open(str(path), "r:*") as tar:
        for member in tar:
            if not member.isfile():
                continue
            members[member.name] = tar.extractfile(member).read()
    return members


def tar_headers(path):
    """(typeflag, name) for every header block of a payload, read block by block the way a Debian
    tar reader reads one: 512-byte blocks, ustar magic at 257, typeflag at 156, octal size at 124,
    data blocks skipped by size. A GNU long name is an 'L' block whose data carries the full name;
    a PAX extended header is an 'x' block, which is what `dpkg -i` refuses."""
    headers = []
    with gzip.open(str(path), "rb") as stream:
        while True:
            block = stream.read(512)
            if len(block) != 512 or block[257:262] != b"ustar":
                break
            typeflag, size_field = block[156:157], block[124:136].split(b"\0")[0]
            records = (int(size_field, 8) + 511) // 512 if size_field else 0
            name = block[0:100].split(b"\0")[0]
            data = stream.read(512 * records)
            if typeflag == b"L":
                name = data.split(b"\0")[0]
            headers.append((typeflag, name))
    return headers


def app_members(members):
    """The application members of a payload (the vendor tree excluded), digested."""
    return {name[len("opt/books/"):]: hashlib.sha256(data).hexdigest()
            for name, data in members.items()
            if name.startswith("opt/books/") and data is not None
            and not name[len("opt/books/"):].startswith("vendor/")}


def application_members(names):
    """The application part of a payload member set: the tree files, not the vendor tree and not
    the per-target operator requirement files."""
    return sorted(name for name in names
                  if name == "LICENSE" or name.startswith(("core/", "config/", "templates/", "docs/manuals/")))
def page_files(html):
    """The payload formats the rendered browser builder offers, read out of its own kit table."""
    match = re.search(r"const files=(\{.*?\});", html)
    if not match:
        raise AssertionError("the rendered page carries no kit table")
    return json.loads(match.group(1))


def page_control(html):
    """The control block the page embeds for the browser to prepend to a .deb."""
    match = re.search(r"atob\('([A-Za-z0-9+/=]+)'\)", html)
    if not match:
        raise AssertionError("the rendered page carries no control block")
    texts = control_texts_from_blob(match.group(1))
    return texts


def control_texts_from_blob(blob):
    parts = ar_members(blob)
    texts = {}
    with tarfile.open(fileobj=io.BytesIO(parts["control.tar.gz"])) as tar:
        for member in tar:
            stream = tar.extractfile(member)
            texts[member.name] = stream.read().decode("utf-8") if stream is not None else ""
    return texts


def dist_snapshot():
    """Every file under dist/, digested. Read only: this proves a build left it alone."""
    if not DIST.is_dir():
        return {}
    return {path.relative_to(DIST).as_posix(): (path.stat().st_size, sha256(path))
            for path in sorted(DIST.rglob("*")) if path.is_file()}


class NativeStartupTests(unittest.TestCase):
    def test_lab_opt_in_is_scoped_to_the_26_04_install_command(self):
        script = control_texts(TARGET_26)["postinst"]
        self.assertIn('case "${BOOKS_LAB_DATA:-0}" in', script)
        self.assertIn("systemd-run --wait --collect --uid=books --gid=books", script)
        self.assertEqual(script.count("--lab-data"), 1)
        self.assertLess(script.index("server.py new --lab-data"), script.index("systemctl enable"))
        self.assertNotIn("BOOKS_LAB_DATA", control_texts(TARGET_24)["postinst"])
        self.assertNotIn(b"--lab-data", build.unit_bytes("books-init.service", TARGET_26))

    def test_package_waits_for_initialization_but_allows_dhcp_retries(self):
        for target in (TARGET_24, TARGET_26):
            with self.subTest(ubuntu=target["os"]):
                script = control_texts(target)["postinst"]
                self.assertTrue(script.startswith("#!/bin/sh\nset -eu\n"))
                self.assertEqual(
                    [line for line in script.splitlines() if line.startswith("systemctl ")],
                    ["systemctl daemon-reload",
                     "systemctl enable books-init.service books.service books-reminders.timer books-network-refresh.timer books-operator.socket",
                     "systemctl start books-init.service",
                     "systemctl --no-block start books.service",
                     "systemctl start books-reminders.timer books-network-refresh.timer books-operator.socket"],
                )


class TargetSelectionTests(unittest.TestCase):
    """Each native target is named, and the build that runs is the one the operator selected."""

    def subtest(self, name):
        holder = tempfile.TemporaryDirectory(prefix="books-ubuntu26-" + name + "-")
        self.addCleanup(holder.cleanup)
        return Path(holder.name)

    def test_the_two_native_targets_are_named_and_kept_apart(self):
        self.assertEqual(sorted(build.TARGETS), ["ubuntu-24.04", "ubuntu-26.04"])
        self.assertEqual((TARGET_24["os"], TARGET_24["python"], TARGET_24["cp"]), ("24.04", "3.12", 312))
        self.assertEqual((TARGET_26["os"], TARGET_26["python"], TARGET_26["cp"]), ("26.04", "3.14", 314))
        self.assertEqual(TARGET_24["formats"], ("deb", "lxc"), "the retained target lost its template")
        self.assertEqual(TARGET_26["formats"], ("deb",),
                         "the 26.04 target builds a template only when its archive is supplied")
        self.assertEqual(TARGET_24["payload"], "Books-Ubuntu.payload")
        self.assertEqual(TARGET_24["lxc_payload"], "Books-LXC.payload")
        self.assertEqual(TARGET_26["payload"], "Books-Ubuntu-26.04.payload")
        self.assertEqual(TARGET_26["lxc_payload"], "Books-LXC-26.04.payload",
                         "the 26.04 target lost the name of its optional template payload")
        self.assertEqual(TARGET_24["requirements"], "requirements-linux-amd64.txt")
        self.assertEqual(TARGET_24["lock"], "requirements-linux-amd64.lock")
        self.assertIsNone(TARGET_26["requirements"], "26.04 must not borrow the 3.12 requirement list")
        self.assertEqual(TARGET_26["lock"], "requirements-linux-amd64-py314.lock")
        self.assertEqual(build.pinned_source(TARGET_24), NATIVE / "requirements-linux-amd64.txt")
        self.assertEqual(build.pinned_source(TARGET_26), LOCK_314)
        self.assertEqual(TARGET_24["output"], ROOT / "dist" / "native")
        self.assertEqual(TARGET_26["output"], ROOT / "dist" / "native-26.04")
        self.assertNotEqual(TARGET_24["output"], TARGET_26["output"],
                            "the 26.04 kit would land in the retained kit's directory")
        self.assertEqual(TARGET_26["template_sha512"], build.TEMPLATE_26_SHA512,
                         "the 26.04 template is not pinned to its canonical constant")
        self.assertEqual(TARGET_26["template_sha512"],
                         "d5607f124d01f8ddfebd8e7da34c0022fb2a464e1662ee1e39a13f5ed1bae08a7364c486247fbd9f69f26c710729884ee5047aadb89f33a40066cd5f0d9def88",
                         "the 26.04 template is not pinned to the official Proxmox archive")
        self.assertEqual(TARGET_24["template_sha512"], build.BASE_SHA512,
                         "the retained 24.04 template checksum changed")
        self.assertEqual(build.with_template(TARGET_26)["formats"], ("deb", "lxc"),
                         "a template build does not widen the deb-only target to both formats")
        self.assertEqual(build.with_template(TARGET_26)["lxc_payload"], "Books-LXC-26.04.payload")
        self.assertEqual(TARGET_26["formats"], ("deb",), "widening mutated the canonical 26.04 target")
        self.assertEqual(build.with_template(TARGET_24)["formats"], ("deb", "lxc"),
                         "widening a target that already builds a template changed it")

    def test_the_command_line_selects_one_target_and_refuses_the_wrong_shape(self):
        retained = build.parse_arguments(["vendor", "ubuntu-24.04-standard.tar.zst"])
        self.assertEqual(retained.target, "ubuntu-24.04")  # the historical positional form
        self.assertEqual(retained.archive.name, "ubuntu-24.04-standard.tar.zst")
        selected = build.parse_arguments(["--target", "ubuntu-26.04", "vendor"])
        self.assertEqual(selected.target, "ubuntu-26.04")
        self.assertIsNone(selected.archive, "a 26.04 build with no archive was not the deb-only path")
        template = build.parse_arguments(["--target", "ubuntu-26.04", "vendor",
                                          "ubuntu-26.04-standard_26.04-1_amd64.tar.zst"])
        self.assertEqual(template.archive.name, "ubuntu-26.04-standard_26.04-1_amd64.tar.zst",
                         "a 26.04 build was refused its optional template archive")
        for arguments, refusal in (
                (["--target", "ubuntu-24.04", "vendor"], "template archive"),
                (["--target", "ubuntu-25.10", "vendor"], "invalid choice")):
            errors = io.StringIO()
            with self.assertRaises(SystemExit, msg=" ".join(arguments)):
                with contextlib.redirect_stderr(errors):
                    build.parse_arguments(arguments)
            self.assertIn(refusal, errors.getvalue(), " ".join(arguments))

    def test_the_26_04_builder_takes_no_template_and_the_24_04_builder_keeps_it(self):
        self.assertNotIn("archive", inspect.signature(build.build_ubuntu26).parameters,
                         "the deb-only builder accepts a rootfs template")
        self.assertIn("archive", inspect.signature(build.build).parameters)
        with self.assertRaises(ValueError) as refused:
            build.build(self.subtest("vendor"), self.subtest("archive") / "template.tar.zst",
                        build_target=TARGET_26)
        self.assertIn("deb-only", str(refused.exception))
        with self.assertRaises(ValueError) as refused:
            build.build_ubuntu26(self.subtest("vendor"), build_target=TARGET_24)
        self.assertIn("deb-only", str(refused.exception))
        self.assertIn("archive", inspect.signature(build.build_ubuntu26_template).parameters,
                      "the 26.04 template builder takes no archive")
        with self.assertRaises(ValueError) as refused:
            build.build_ubuntu26_template(self.subtest("vendor"),
                                          self.subtest("archive") / "template.tar.zst",
                                          build_target=TARGET_24)
        self.assertIn("deb-only", str(refused.exception), "the 26.04 template builder ran on 24.04")
        with self.assertRaises(ValueError) as refused:
            build.build_ubuntu26_template(self.subtest("vendor"), None, build_target=TARGET_26)
        self.assertIn("needs the pinned template archive", str(refused.exception))

    def test_the_command_line_cannot_name_an_alternate_lock(self):
        """A build the operator runs always checks and packages the target's own canonical reviewed
        pin file. `lock=` stays only as the tests' fixture route."""
        for arguments in (["vendor", "ubuntu-24.04-standard.tar.zst"],
                          ["--target", "ubuntu-24.04", "vendor", "ubuntu-24.04-standard.tar.zst"],
                          ["--target", "ubuntu-26.04", "vendor"]):
            parsed = build.parse_arguments(arguments)
            self.assertFalse(hasattr(parsed, "lock"), "the CLI still accepts an alternate lock")
        errors = io.StringIO()
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(errors):
                build.parse_arguments(["--target", "ubuntu-26.04", "vendor", "--lock", "other.lock"])
        self.assertIn("unrecognized arguments", errors.getvalue())
        self.assertIn("lock", inspect.signature(build.build_ubuntu26).parameters,
                      "the test fixture lost its lock route")
        self.assertIn("lock", inspect.signature(build.pinned_source).parameters)
        if LOCK_314.is_file():
            self.assertEqual(build.pinned_source(TARGET_26), LOCK_314,
                             "a command-line build no longer uses the canonical 3.14 lock")

    def test_an_unknown_target_is_refused_by_name(self):
        with self.assertRaises(ValueError) as refused:
            build.target("ubuntu-25.10")
        self.assertIn("ubuntu-24.04, ubuntu-26.04", str(refused.exception))


class WheelGateTests(unittest.TestCase):
    """A vendor built for another interpreter, or for another kind of guest, is refused at the
    packaging gate instead of failing later on a guest."""

    def subtest(self, name):
        holder = tempfile.TemporaryDirectory(prefix="books-ubuntu26-wheels-")
        self.addCleanup(holder.cleanup)
        return Path(holder.name)

    def pins(self):
        return build.pinned_requirements(LOCK_314 if LOCK_314.is_file() else REQUIREMENTS)

    def test_a_314_vendor_is_accepted_for_26_04_and_refused_for_24_04(self):
        pins = self.pins()
        vendor = wheel_vendor(self.subtest("cp314") / "vendor", pins, 314)
        build.check_vendor(vendor, build.pinned_source(TARGET_26,
                                                       lock_fixture(self.subtest("lock") / "match.lock", pins)))
        build.check_wheels(vendor, TARGET_26)
        with self.assertRaises(ValueError) as refused:
            build.check_wheels(vendor, TARGET_24)
        message = str(refused.exception)
        self.assertIn("not usable on Ubuntu 24.04 / Python 3.12", message)
        self.assertIn("cp314", message)
        self.assertIn("aiohttp", message)

    def test_a_312_vendor_is_accepted_for_24_04_and_refused_for_26_04(self):
        pins = self.pins()
        vendor = wheel_vendor(self.subtest("cp312") / "vendor", pins, 312)
        build.check_vendor(vendor, build.pinned_source(TARGET_24))
        build.check_wheels(vendor, TARGET_24)
        with self.assertRaises(ValueError) as refused:
            build.check_wheels(vendor, TARGET_26)
        message = str(refused.exception)
        self.assertIn("not usable on Ubuntu 26.04 / Python 3.14", message)
        self.assertIn("cp312", message)
        self.assertIn("aiohttp", message)

    def test_pure_python_and_abi3_wheels_are_accepted_on_both_targets(self):
        pins = self.pins()
        tags = build.wheel_tags(wheel_vendor(self.subtest("mixed") / "vendor", pins, 314))
        self.assertEqual(tags["cryptography-51.0.1"], {"cp311-abi3-manylinux_2_34_x86_64"})
        self.assertEqual(tags["Django-5.2.20"], {"py3-none-any"})
        pure = {name for name, declared in tags.items() if declared == {"py3-none-any"}}
        self.assertTrue("Django-5.2.20" in pure and pure, "the fixture declares no pure-python wheel")
        self.assertEqual(tags["cryptography-51.0.1"], {"cp311-abi3-manylinux_2_34_x86_64"})
        for name in sorted(pure | {"cryptography-51.0.1"}):
            for target in (TARGET_24, TARGET_26):
                self.assertTrue(any(build.wheel_is_compatible(tag, target) for tag in tags[name]),
                                name + " " + str(sorted(tags[name])) + " is refused on " + target["os"])
        bound = sorted(set(tags) - pure - {"cryptography-51.0.1"})
        self.assertTrue(bound, "the fixture declares no target-bound wheel")
        for name in bound:
            self.assertFalse(any(build.wheel_is_compatible(tag, TARGET_24) for tag in tags[name]),
                             name + " is a 3.14 extension accepted on 3.12")
        # abi3 is forward compatible; an exact cp tag for another CPython is not.
        self.assertTrue(build.wheel_is_compatible("cp311-abi3-manylinux_2_34_x86_64", TARGET_26))
        self.assertTrue(build.wheel_is_compatible("cp311-abi3-manylinux_2_34_x86_64", TARGET_24))
        self.assertFalse(build.wheel_is_compatible("cp311-cp311-manylinux_2_34_x86_64", TARGET_26))
        self.assertFalse(build.wheel_is_compatible("cp314-cp314-manylinux_2_17_x86_64", TARGET_24))
        self.assertTrue(build.wheel_is_compatible("py2.py3-none-any", TARGET_26))
        self.assertFalse(build.wheel_is_compatible("cp314-cp314-macosx_11_0_arm64", TARGET_26))

    def test_a_wheel_built_for_another_platform_is_refused_on_both_targets(self):
        pins = self.pins()
        windows = wheel_vendor(self.subtest("windows") / "vendor", pins, 314,
                               override={"aiohttp": ["cp314-cp314-win_amd64"]})
        with self.assertRaises(ValueError) as refused:
            build.check_wheels(windows, TARGET_26)
        self.assertIn("aiohttp-3.14.5: cp314-cp314-win_amd64", str(refused.exception))
        musl = wheel_vendor(self.subtest("musl") / "vendor", pins, 312,
                            override={"lxml": ["cp312-cp312-musllinux_1_2_x86_64"]})
        with self.assertRaises(ValueError) as refused:
            build.check_wheels(musl, TARGET_24)
        self.assertIn("lxml-6.2.1: cp312-cp312-musllinux_1_2_x86_64", str(refused.exception))

    def test_missing_wheel_metadata_is_refused_only_where_it_is_required(self):
        pins = self.pins()
        silent = wheel_vendor(self.subtest("silent") / "vendor", pins, 312, wheelless=("aiohttp", "cffi"))
        with self.assertRaises(ValueError) as refused:
            build.check_wheels(silent, TARGET_26)
        self.assertIn("no wheel tag declared", str(refused.exception))
        # The retained 24.04 path tolerates a vendor that predates this metadata, so its own
        # historical fixture still packages.
        build.check_wheels(silent, TARGET_24, require=False)
        legacy = approved_vendor_fixture(self.subtest("legacy") / "vendor")
        build.check_vendor(legacy)  # the unchanged single-argument call
        build.check_wheels(legacy, TARGET_24, require=False)

    def test_the_vendor_must_be_exactly_the_pinned_set(self):
        pins = self.pins()
        vendor = wheel_vendor(self.subtest("vendor") / "vendor", pins, 314)
        shifted = lock_fixture(self.subtest("shifted") / "shifted.lock", pins)
        shifted.write_text(shifted.read_text(encoding="utf-8").replace(pins[0], "Django==5.2.19"),
                           encoding="utf-8")
        with self.assertRaises(ValueError) as refused:
            build.check_vendor(vendor, shifted)
        self.assertIn("Unexpected Linux package set", str(refused.exception))
        build.check_vendor(vendor, build.pinned_source(TARGET_26,
                                                       lock_fixture(self.subtest("match") / "match.lock", pins)))
        for bad in ("", "# only comments\n", "Django 5.2.20\n", "--hash=sha256:aa\n"):
            broken = self.subtest("broken") / ("broken-%d.lock" % len(bad))
            broken.write_text(bad, encoding="utf-8")
            with self.assertRaises(ValueError):
                build.pinned_requirements(broken)
        unterminated = self.subtest("unterminated") / "unterminated.lock"
        unterminated.write_text("Django==5.2.20 --hash=sha256:aa\\\n", encoding="utf-8")
        with self.assertRaises(ValueError) as refused:
            build.pinned_requirements(unterminated)
        self.assertIn("Unterminated requirement line", str(refused.exception))
        duplicated = self.subtest("duplicated") / "duplicated.lock"
        duplicated.write_text("Django==5.2.20\nDjango==5.2.20\n", encoding="utf-8")
        with self.assertRaises(ValueError) as refused:
            build.pinned_requirements(duplicated)
        self.assertIn("Duplicate pin", str(refused.exception))

    def test_an_alternate_lock_must_name_the_reviewed_names_and_versions(self):
        """The fixture lock route is checked against the reviewed set: it may repeat the reviewed pins
        from a disposable directory, never replace them."""
        pins = self.pins()
        matching = lock_fixture(self.subtest("matching") / "matching.lock", pins)
        self.assertEqual(build.pinned_requirements(build.pinned_source(TARGET_26, matching)), pins)
        shifted = lock_fixture(self.subtest("shifted") / "shifted.lock", pins)
        shifted.write_text(shifted.read_text(encoding="utf-8").replace(pins[0], "Django==5.2.19"),
                           encoding="utf-8")
        with self.assertRaises(ValueError) as refused:
            build.pinned_source(TARGET_26, shifted)
        message = str(refused.exception)
        self.assertIn("does not match the reviewed Ubuntu 26.04 package set", message)
        self.assertIn("missing " + pins[0], message)
        self.assertIn("extra Django==5.2.19", message)
        dropped = lock_fixture(self.subtest("dropped") / "dropped.lock", pins[1:])
        with self.assertRaises(ValueError) as refused:
            build.pinned_source(TARGET_26, dropped)
        self.assertIn("missing " + pins[0], str(refused.exception))
        absent = self.subtest("absent") / "absent.lock"
        with self.assertRaises(ValueError) as refused:
            build.pinned_source(TARGET_26, absent)
        self.assertIn("Missing the pinned 26.04 lock", str(refused.exception))
        unusable = self.subtest("unusable") / "unusable.lock"
        unusable.write_text("Django 5.2.20\n", encoding="utf-8")
        with self.assertRaises(ValueError) as refused:
            build.pinned_source(TARGET_26, unusable)
        self.assertIn("Unusable pinned requirement list", str(refused.exception))

    def test_the_canonical_314_lock_is_named_and_pins_the_same_set(self):
        """The sibling lock the owner supplies is the canonical pin for 26.04. Its hashes differ
        from the 3.12 lock because the wheels differ; the package set is the same reviewed set."""
        if not LOCK_314.is_file():
            self.skipTest("the 3.14 lock has not been supplied on this checkout: " + str(LOCK_314))
        pins_314 = build.pinned_requirements(LOCK_314)
        self.assertEqual(pins_314, build.pinned_requirements(REQUIREMENTS),
                         "the 3.14 lock pins a different package set than the reviewed list")
        self.assertEqual(len(pins_314), len(set(pins_314)))
        text = LOCK_314.read_text(encoding="utf-8")
        self.assertEqual(text.count("--hash=sha256:"), len(pins_314), "the 3.14 lock is not fully pinned")
        self.assertNotEqual(text, LOCK_312.read_text(encoding="utf-8"),
                            "the 3.14 lock is a copy of the 3.12 lock: the wheels are not separate")
        self.assertEqual(build.pinned_source(TARGET_26), LOCK_314)


class RetainedTwentyFourTests(unittest.TestCase):
    """What the owner already accepted keeps working, member for member."""

    def subtest(self, name):
        holder = tempfile.TemporaryDirectory(prefix="books-ubuntu24-" + name + "-")
        self.addCleanup(holder.cleanup)
        return Path(holder.name)

    def test_the_retained_24_04_builder_apis_are_unchanged(self):
        self.assertEqual(build.control(), build.control(TARGET_24), "control() changed its default")
        self.assertEqual(control_texts(TARGET_24)["preinst"].splitlines()[3],
                         '[ "$ID:$VERSION_ID" = ubuntu:24.04 ] || exit 1')
        self.assertIn("Depends: python3.12, libpython3.12-stdlib, systemd, ca-certificates",
                      control_texts(TARGET_24)["control"])
        vendor = approved_vendor_fixture(self.subtest("vendor") / "vendor")  # the historical WHEEL-less fixture
        build.check_vendor(vendor)
        stream = io.BytesIO()
        with tarfile.open(mode="w:gz", fileobj=stream) as tar:
            build.app(tar, vendor)
        with tarfile.open(fileobj=io.BytesIO(stream.getvalue())) as tar:
            members = {member.name: (tar.extractfile(member).read() if member.isfile() else None)
                       for member in tar}
        expected = tree_app_members()
        built = app_members(members)
        self.assertEqual(sorted(expected), sorted(built),
                         "the retained path no longer packages exactly this tree's application")
        for name in ("requirements-linux-amd64.txt", "requirements-linux-amd64.lock", "DEPENDENCIES.md"):
            self.assertIn(name, built, "the retained payload lost " + name)
        for unit in ("books.service", "books-init.service", "books-reminders.service"):
            data = members["etc/systemd/system/" + unit]
            self.assertIn(b"/usr/bin/python3.12", data)
            self.assertNotIn(b"python3.14", data)
        rendered = b"".join(members["etc/systemd/system/" + unit] for unit in
                            ("books.service", "books-init.service", "books-reminders.service"))
        rendered += control_texts(TARGET_24)["control"].encode("utf-8") + rendered
        self.assertNotIn(b"26.04", rendered, "the retained package names the other target")

    def test_the_retained_24_04_deb_payload_is_gnu_tar_without_pax_headers(self):
        """The retained target carries the same 108-character vendor member, so its deb data
        payload needs the same GNU format. A synthetic stand-in guest stands in for the pinned
        template's contents; this test never reads or ships the real template."""
        out = self.subtest("deb-payload")
        dest = out / "Books-Ubuntu.payload"
        vendor = wheel_vendor(out / "vendor", build.pinned_requirements(REQUIREMENTS), 312)
        source = synthetic_guest(out / "guest.tar")
        with build.deb_payload_writer(dest) as tar:
            build.payload(tar, TARGET_24, vendor, source)  # the historical call names no kind: deb is the default
        headers = tar_headers(dest)
        flags = {flag for flag, _ in headers}
        for pax in (b"x", b"X", b"g"):
            self.assertNotIn(pax, flags, "the retained deb payload carries a PAX header dpkg refuses")
        self.assertEqual([name for flag, name in headers if flag == b"L"],
                         [LONG_MEMBER.encode("utf-8")], "the 24.04 payload lost its GNU long name")
        members = {}
        with tarfile.open(dest, "r:*") as tar:  # a deb payload declares its directories too,
            for member in tar:                  # so this reads regular files, not directory entries
                if not member.isfile():
                    continue
                members[member.name] = tar.extractfile(member).read()
        for name, _ in GUEST_ROOTFS:
            self.assertNotIn(name, members, "the .deb payload embedded the guest root filesystem")
        self.assertFalse(any(name.startswith("bin/") for name in members), "the .deb payload carries a rootfs bin/")
        self.assertIn(LONG_MEMBER, members, "the long vendor member was lost from the 24.04 payload")
        self.assertEqual(members[LONG_MEMBER], LONG_BYTES)
        self.assertEqual(members["opt/books/DEPENDENCIES.md"], (NATIVE / "DEPENDENCIES.md").read_bytes(),
                         "the retained 24.04 inventory bytes changed")
        names = [name for _, name in headers]
        for unit in ("books.service", "books-init.service", "books-identity.service",
                     "books-reminders.timer", "books-reminders.service"):
            self.assertIn(b"etc/systemd/system/" + unit.encode("utf-8"), names,
                          "the payload lost the unit path " + unit)
        for unit in ("books.service", "books-init.service", "books-reminders.service"):
            data = members["etc/systemd/system/" + unit]
            self.assertIn(b"/usr/bin/python3.12", data)
            self.assertNotIn(b"python3.14", data)

    def test_the_retained_24_04_page_offers_both_formats_and_gates_on_24_04(self):
        out = self.subtest("kit")
        payloads = [("deb", "Books-Ubuntu.payload", "a" * 64), ("lxc", "Books-LXC.payload", "b" * 64)]
        html = build.render_html(TARGET_24, payloads, build.release_manifest(), out)
        files = page_files(html)
        self.assertEqual(sorted(files), ["deb", "lxc"], "the retained kit lost the template option")
        self.assertEqual(files["lxc"][0], "Books-LXC.payload")
        self.assertEqual(files["deb"][0], "Books-Ubuntu.payload")
        self.assertIn('<option value="lxc">Proxmox', html)
        self.assertIn("Ubuntu 24.04 x86-64", html)
        self.assertIn("new Ubuntu 24.04 machine", html)
        texts = page_control(html)
        self.assertIn("= ubuntu:24.04", texts["preinst"])
        self.assertIn("python3.12", texts["control"])
        self.assertNotIn("26.04", html)
        self.assertNotIn("python3.14", html)
        self.assertEqual(sorted(set(re.findall(r"__[A-Z][A-Z0-9_]*__", html))), [])
        (out / "Prepare Books.html").write_text(html, encoding="utf-8")
        self.assertIn("Prepare Books.html", [path.name for path in out.iterdir()])


class ArtifactKindTests(unittest.TestCase):
    """The packaging defect: which artifact a payload writes is named, never inferred from the
    target's format list. The retained 24.04 target builds both formats, and that is where a .deb
    used to receive the whole guest root filesystem. Synthetic guest, synthetic vendor, no template
    read, no Linux guest."""

    def subtest(self, name):
        holder = tempfile.TemporaryDirectory(prefix="books-artifact-kind-")
        self.addCleanup(holder.cleanup)
        return Path(holder.name)

    def kit(self, name):
        """One run of the retained dual-format loop over a synthetic guest: both artifacts this
        target builds, from one vendor and one guest source, through the writers the build uses."""
        root = self.subtest(name)
        vendor = wheel_vendor(root / "vendor", build.pinned_requirements(REQUIREMENTS), 312)
        source = synthetic_guest(root / "guest.tar")
        built = {}
        for kind in TARGET_24["formats"]:
            dest = write_payload(root / "kit" / build.payload_name(kind, TARGET_24),
                                 TARGET_24, vendor, source, kind=kind)
            built[kind] = (dest, regular_members(dest))
        self.assertEqual(sorted(built), sorted(TARGET_24["formats"]), "the dual-format loop wrote one artifact")
        return built

    def test_the_deb_excludes_the_guest_the_lxc_includes_it_and_both_carry_the_app(self):
        built = self.kit("dual")
        deb, lxc = built["deb"][1], built["lxc"][1]
        self.assertNotIn(GUEST_SENTINEL, deb, "the .deb payload embedded the synthetic guest file")
        self.assertEqual(lxc[GUEST_SENTINEL], GUEST_BYTES, "the LXC payload lost the guest root filesystem")
        for name, _ in GUEST_ROOTFS:
            self.assertNotIn(name, deb, "the .deb payload carries the rootfs member " + name)
            self.assertIn(name, lxc, "the LXC payload lost the rootfs member " + name)
        top = sorted({name.split("/")[0] for name in deb})
        self.assertEqual(top, ["etc", "opt", "usr"], "the .deb payload carries a rootfs: " + str(top))
        self.assertIn("bin", {name.split("/")[0] for name in lxc}, "the LXC payload is not a rootfs")
        self.assertEqual(app_members(deb), app_members(lxc), "the application is not packaged identically in both")
        for name in ("opt/books/LICENSE", "etc/systemd/system/books.service", "usr/lib/sysusers.d/books.conf"):
            self.assertIn(name, deb, "the .deb payload lost " + name)
            self.assertIn(name, lxc, "the LXC payload lost " + name)

    def test_the_24_04_deb_payload_declares_directories_in_gnu_tar(self):
        dest = self.kit("dirs")["deb"][0]
        headers = tar_headers(dest)
        flags = {flag for flag, _ in headers}
        self.assertIn(b"5", flags, "the 24.04 deb payload declares no directories")
        for pax in (b"x", b"X", b"g"):
            self.assertNotIn(pax, flags, "the 24.04 deb payload carries a PAX header dpkg refuses")
        names = {name for _, name in headers}
        for wanted in (b"opt/books/", b"etc/systemd/system/", b"usr/lib/sysusers.d/"):
            self.assertIn(wanted, names, "the 24.04 deb payload declares no directory " + wanted.decode())

    def test_an_invalid_kind_or_a_missing_guest_is_refused(self):
        root = self.subtest("refusals")
        vendor = wheel_vendor(root / "vendor", build.pinned_requirements(REQUIREMENTS), 312)
        source = synthetic_guest(root / "guest.tar")
        for build_target, kind, guest_source, refusal in (
                (TARGET_24, "tar", source, "builds no tar payload"),
                (TARGET_26, "lxc", source, "builds no lxc payload"),
                (TARGET_24, "lxc", None, "needs the guest rootfs")):
            with self.assertRaises(ValueError, msg=kind + " on Ubuntu " + build_target["os"]) as refused:
                with tarfile.open(mode="w:gz", fileobj=io.BytesIO()) as tar:
                    build.payload(tar, build_target, vendor, guest_source, kind=kind)
            self.assertIn(refusal, str(refused.exception))
        for kind in ("tar", "lxc"):
            with self.assertRaises(ValueError) as refused:
                build.payload_name(kind, TARGET_26)
            self.assertIn("builds no " + kind + " payload", str(refused.exception))
        self.assertEqual(build.payload_name("deb", TARGET_24), "Books-Ubuntu.payload")
        self.assertEqual(build.payload_name("lxc", TARGET_24), "Books-LXC.payload")
        self.assertEqual(build.payload_name("deb", TARGET_26), "Books-Ubuntu-26.04.payload")


class Ubuntu26KitTests(unittest.TestCase):
    """One real run of the 26.04 builder, against a synthetic 3.14 vendor in a temporary output
    directory, with no template, no wheel download and no guest."""

    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory(prefix="books-ubuntu26-kit-")
        cls.root = Path(cls.scratch.name)
        cls.pins = build.pinned_requirements(LOCK_314 if LOCK_314.is_file() else REQUIREMENTS)
        cls.canonical = LOCK_314.is_file()
        cls.lock = LOCK_314 if cls.canonical else lock_fixture(cls.root / "fixture.lock", cls.pins)
        cls.vendor = wheel_vendor(cls.root / "vendor", cls.pins, 314)
        cls.out = cls.root / "kit"
        cls.dist_before = dist_snapshot()
        cls.payload = build.build_ubuntu26(cls.vendor, out=cls.out, lock=cls.lock)
        cls.dist_after = dist_snapshot()
        cls.members = payload_members(cls.payload)
        cls.html = (cls.out / "Prepare Books.html").read_text(encoding="utf-8")
        cls.manifest = json.loads((cls.out / "manifest.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        cls.scratch.cleanup()

    def subtest(self, name):
        holder = tempfile.TemporaryDirectory(prefix="books-ubuntu26-26-")
        self.addCleanup(holder.cleanup)
        return Path(holder.name)

    def test_the_26_04_build_writes_a_deb_only_kit_into_its_own_directory(self):
        self.assertEqual(self.payload.name, "Books-Ubuntu-26.04.payload")
        self.assertEqual(self.payload.parent, self.out)
        self.assertEqual(sorted(path.name for path in self.out.iterdir()),
                         ["Books-Ubuntu-26.04.payload", "Prepare Books.html", "manifest.json"])
        top = sorted({name.split("/")[0] for name in self.members})
        self.assertEqual(top, ["etc", "opt", "usr"], "the deb-only payload carries a rootfs: " + str(top))
        for marker in ("bin/", "usr/bin/", "etc/passwd", "etc/ssh/", "var/lib/books/"):
            self.assertFalse(any(name.startswith(marker) for name in self.members), marker)
        self.assertTrue(any(name.startswith("opt/books/vendor/") for name in self.members),
                        "the payload carries no bundled vendor")
        self.assertEqual(self.dist_before, self.dist_after, "the build wrote into dist/")

    def test_the_26_04_payload_carries_3_14_units_and_its_own_canonical_lock(self):
        units = [name for name in self.members if name.startswith("etc/systemd/system/books")]
        self.assertEqual(len(units), 10)
        for name in units:
            data = self.members[name] or b""
            if b"python3" in data:
                self.assertIn(b"/usr/bin/python3.14", data, name)
                self.assertNotIn(b"python3.12", data, name)
        built = app_members(self.members)
        expected = tree_app_members()
        self.assertEqual(application_members(expected), application_members(built),
                         "the 26.04 payload does not package exactly this tree's application")
        for name in build.LAUNCHER:
            self.assertIn(name, built, "the 26.04 payload lost " + name)
            self.assertEqual(built[name], expected[name], "the 26.04 payload packaged a different " + name)
        self.assertIn(LOCK_314.name if self.canonical else self.lock.name, built)
        self.assertNotIn("requirements-linux-amd64.txt", built, "the 3.12 list travelled in a 3.14 kit")
        self.assertNotIn("requirements-linux-amd64.lock", built, "the 3.12 lock travelled in a 3.14 kit")
        self.assertIn("DEPENDENCIES.md", built, "the dependency and license inventory did not travel with the 3.14 wheels")
        packaged = [name for name in self.members if name.startswith("opt/books/") and name.endswith(".lock")]
        self.assertEqual(len(packaged), 1)
        self.assertEqual(hashlib.sha256(self.members[packaged[0]]).hexdigest(), sha256(self.lock),
                         "the payload does not carry the lock this build was checked against")
        tags = build.wheel_tags(self.vendor)
        for name, declared in tags.items():
            self.assertTrue(any(build.wheel_is_compatible(tag, TARGET_26) for tag in declared), name)

    def test_the_26_04_data_payload_is_gnu_tar_with_no_pax_header(self):
        """What a real `dpkg -i` reads: 512-byte blocks. GNU long-name blocks are accepted;
        PAX extended headers ('x', 'X', 'g') are what the December 26.04 install refused."""
        self.assertEqual(build.DATA_FORMAT, tarfile.GNU_FORMAT)
        headers = tar_headers(self.payload)
        flags = {flag for flag, _ in headers}
        for pax in (b"x", b"X", b"g"):
            self.assertNotIn(pax, flags, "the 26.04 payload carries a PAX header dpkg refuses")
        self.assertEqual([name for flag, name in headers if flag == b"L"],
                         [LONG_MEMBER.encode("utf-8")],
                         "the 108-character vendor member was not carried as one GNU long name")
        self.assertEqual(len(LONG_MEMBER), 108)
        self.assertIn(LONG_MEMBER, self.members, "the long vendor member was lost from the payload")
        self.assertEqual(self.members[LONG_MEMBER], LONG_BYTES, "the long member's bytes changed")
        names = [name for _, name in headers]
        for unit in ("books.service", "books-init.service", "books-identity.service",
                     "books-reminders.timer", "books-reminders.service"):
            self.assertIn(b"etc/systemd/system/" + unit.encode("utf-8"), names,
                          "the payload lost the unit path " + unit)

    def test_the_26_04_deb_payload_declares_its_directories(self):
        """The 26.04 .deb keeps the same GNU headers with explicit directories as the 24.04 .deb."""
        headers = tar_headers(self.payload)
        self.assertIn(b"5", {flag for flag, _ in headers}, "the 26.04 deb payload declares no directories")
        names = {name for _, name in headers}
        for wanted in (b"opt/books/", b"etc/systemd/system/", b"usr/lib/sysusers.d/"):
            self.assertIn(wanted, names, "the 26.04 deb payload declares no directory " + wanted.decode())

    def test_the_26_04_payload_carries_the_inventory_rendered_for_3_14(self):
        """DEPENDENCIES.md travels with the 3.14 wheels: the reviewed package and license rows
        are identical to the 24.04 inventory, and only the platform intro line is rendered."""
        packaged = self.members["opt/books/DEPENDENCIES.md"]
        published = (NATIVE / "DEPENDENCIES.md").read_bytes()

        def platform(text):
            lines = [line for line in text.splitlines() if line.startswith(b"Ubuntu ")]
            self.assertEqual(len(lines), 1, "the inventory does not name exactly one platform")
            return lines[0], [line for line in text.splitlines() if not line.startswith(b"Ubuntu ")]

        wanted_line, wanted_rows = platform(packaged)
        carried_line, carried_rows = platform(published)
        self.assertIn(b"Ubuntu 26.04", wanted_line)
        self.assertIn(b"CPython 3.14", wanted_line)
        self.assertNotIn(b"24.04", wanted_line)
        self.assertIn(b"Ubuntu 24.04", carried_line)
        self.assertIn(b"CPython 3.12", carried_line)
        self.assertEqual(wanted_rows, carried_rows,
                         "the dependency and license inventory is not the reviewed set that travels with the 3.14 wheels")

    def test_the_26_04_page_hides_the_template_option_and_carries_the_26_04_gate(self):
        files = page_files(self.html)
        self.assertEqual(sorted(files), ["deb"], "the 26.04 kit offers a format it cannot build")
        self.assertEqual(files["deb"], [self.payload.name,
                                        hashlib.sha256(self.payload.read_bytes()).hexdigest()])
        self.assertNotIn('<option value="lxc"', self.html, "the 26.04 kit offers a template it cannot build")
        self.assertNotIn("lxc", page_files(self.html))
        self.assertIn("Ubuntu 26.04 x86-64", self.html)
        self.assertIn("new Ubuntu 26.04 machine", self.html)
        self.assertIn("Ubuntu 26.04 amd64 only", self.html)
        self.assertIn("reset();", self.html, "the page would label a payload this kit does not build")
        texts = page_control(self.html)
        self.assertIn("Version: 0.1.1\n", texts["control"])
        self.assertIn("books-preview_0.1.1_amd64.deb", self.html)
        self.assertIn('"$ID:$VERSION_ID" = ubuntu:26.04', texts["preinst"])
        self.assertIn("Depends: python3.14, libpython3.14-stdlib, systemd, ca-certificates", texts["control"])
        self.assertIn("Description: Books private installation preview for Ubuntu 26.04", texts["control"])
        self.assertNotIn("python3.12", texts["control"] + texts["preinst"])
        self.assertEqual(sorted(set(re.findall(r"__[A-Z][A-Z0-9_]*__", self.html))), [])

    def test_the_26_04_build_refuses_a_312_vendor_before_writing_anything(self):
        vendor = wheel_vendor(self.subtest("cp312") / "vendor", self.pins, 312)
        out = self.root / "refused-kit"
        with self.assertRaises(ValueError) as refused:
            build.build_ubuntu26(vendor, out=out, lock=self.lock)
        self.assertIn("not usable on Ubuntu 26.04 / Python 3.14", str(refused.exception))
        self.assertFalse(out.exists(), "a refused build created its output directory")

    def test_the_26_04_build_refuses_a_missing_or_unreviewed_lock(self):
        missing = self.subtest("missing") / "requirements-linux-amd64-py314.lock"
        with self.assertRaises(ValueError) as refused:
            build.build_ubuntu26(self.vendor, out=self.root / "no-lock", lock=missing)
        self.assertIn("Missing the pinned 26.04 lock", str(refused.exception))
        self.assertFalse((self.root / "no-lock").exists())
        shifted = lock_fixture(self.subtest("shifted") / "shifted.lock", self.pins)
        shifted.write_text(shifted.read_text(encoding="utf-8").replace("Django==5.2.20", "Django==5.2.19"),
                           encoding="utf-8")
        with self.assertRaises(ValueError) as refused:
            build.build_ubuntu26(self.vendor, out=self.root / "wrong-lock", lock=shifted)
        message = str(refused.exception)
        self.assertIn("does not match the reviewed Ubuntu 26.04 package set", message)
        self.assertIn("missing Django==5.2.20", message)
        self.assertIn("extra Django==5.2.19", message)
        self.assertFalse((self.root / "wrong-lock").exists())
        dropped = lock_fixture(self.subtest("dropped") / "dropped.lock", self.pins[1:])
        with self.assertRaises(ValueError) as refused:
            build.build_ubuntu26(self.vendor, out=self.root / "short-lock", lock=dropped)
        self.assertIn("does not match the reviewed Ubuntu 26.04 package set", str(refused.exception))
        self.assertFalse((self.root / "short-lock").exists())
        if self.canonical:  # the vendor matches the canonical lock, so only the existing payload blocks it
            with self.assertRaises(ValueError) as refused:
                build.build_ubuntu26(self.vendor, out=self.out)
            self.assertIn("Refusing to overwrite an existing payload", str(refused.exception))

    def test_the_26_04_manifest_names_its_target_and_claims_no_platform(self):
        used = self.lock.name  # the canonical reviewed lock for any build the CLI runs
        self.assertEqual(self.manifest["target"], {"os": "26.04", "python": "3.14", "wheel_gate": "cp314",
                                                   "lock": used, "formats": ["deb"]})
        packaged = [name for name in self.members if name.startswith("opt/books/") and name.endswith(".lock")]
        self.assertEqual(packaged, ["opt/books/" + used], "the manifest names a lock this kit does not carry")
        if self.canonical:
            self.assertEqual(used, TARGET_26["lock"], "the canonical 3.14 lock is no longer the one named")
        self.assertEqual(self.manifest["platform_claim"], "none")
        self.assertEqual(self.manifest["supported_sources"], ["0070_book_setup"])
        self.assertIn("verified recovery copy", self.manifest["supported_sources_status"])
        self.assertEqual(self.manifest["migration_head"], build.release_manifest()["migration_head"])
        names = [entry["name"] for entry in self.manifest["artifacts"]]
        self.assertEqual(names, ["Prepare Books.html", "Books-Ubuntu-26.04.payload"])
        for entry in self.manifest["artifacts"]:
            path = self.out / entry["name"]
            self.assertEqual(sha256(path), entry["sha256"], entry["name"])
            if "bytes" in entry:  # the page entry carries its digest only, as the retained manifest does
                self.assertEqual(path.stat().st_size, entry["bytes"], entry["name"])
        self.assertIn("bytes", self.manifest["artifacts"][1], "the payload is not sized in the manifest")
        self.assertNotIn("target", json.loads((NATIVE / "release.json").read_text(encoding="utf-8")),
                         "the packaged release manifest was changed for one target")


class Ubuntu26TemplateTests(unittest.TestCase):
    """The optional Ubuntu 26.04 LXC template build DEC-TECH-004 adds, alongside the unchanged
    deb-only path. Synthetic guest, synthetic 3.14 vendor, no real template read and no zstd stream
    decompressed here: the both-format packaging is exercised through `assemble_kit` (which takes an
    already-decompressed guest), and every refusal is one that happens before any archive is
    decompressed, so the whole class runs with no `zstandard` and no Linux guest. `dist/` is read
    only."""

    def subtest(self, name):
        holder = tempfile.TemporaryDirectory(prefix="books-ubuntu26-template-")
        self.addCleanup(holder.cleanup)
        return Path(holder.name)

    def pins(self):
        return build.pinned_requirements(LOCK_314 if LOCK_314.is_file() else REQUIREMENTS)

    def lock(self, root):
        return LOCK_314 if LOCK_314.is_file() else lock_fixture(root / "lock.lock", self.pins())

    def fixture_target(self, archive):
        """A copy of the 26.04 target pinned to a synthetic archive's own digest, so a test can pass
        the template gate without shipping the real template. The canonical TARGET_26 is untouched."""
        fixture = dict(TARGET_26)
        fixture["template_sha512"] = sha512(archive)
        return fixture

    def test_the_template_build_writes_both_formats_and_the_deb_never_carries_the_guest(self):
        root = self.subtest("both")
        vendor = wheel_vendor(root / "vendor", self.pins(), 314)
        source = synthetic_guest(root / "guest.tar")
        lock = self.lock(root)
        manifest = build.release_manifest()
        widened = build.with_template(TARGET_26)  # the canonical target stays deb-only
        out = root / "kit"
        dist_before = dist_snapshot()
        payloads, html = build.assemble_kit(vendor, widened, source, manifest, out, pin_file=lock)
        build.write_manifest(out, manifest, html,
                             [{"name": name, "sha256": digest, "bytes": size} for _, name, digest, size in payloads],
                             widened, pin_file=lock)
        self.assertEqual(dist_before, dist_snapshot(), "the template build wrote into dist/")
        self.assertEqual(sorted(path.name for path in out.iterdir()),
                         ["Books-LXC-26.04.payload", "Books-Ubuntu-26.04.payload",
                          "Prepare Books.html", "manifest.json"])
        self.assertEqual([kind for kind, _, _, _ in payloads], ["deb", "lxc"])
        deb, lxc = out / "Books-Ubuntu-26.04.payload", out / "Books-LXC-26.04.payload"
        deb_members, lxc_members = payload_members(deb), regular_members(lxc)
        self.assertEqual(sorted({name.split("/")[0] for name in deb_members}), ["etc", "opt", "usr"],
                         "the template build's .deb payload carries a rootfs")
        self.assertIn("bin", {name.split("/")[0] for name in lxc_members}, "the template payload is not a rootfs")
        self.assertNotIn(GUEST_SENTINEL, deb_members, "the .deb payload embedded the guest root filesystem")
        self.assertEqual(lxc_members[GUEST_SENTINEL], GUEST_BYTES, "the template payload lost the guest")
        for name, _ in GUEST_ROOTFS:
            self.assertNotIn(name, deb_members, "the .deb payload carries the rootfs member " + name)
            self.assertIn(name, lxc_members, "the template payload lost the rootfs member " + name)
        self.assertEqual(app_members(deb_members), app_members(lxc_members),
                         "the application is not packaged identically in both formats")
        headers = tar_headers(deb)
        flags = {flag for flag, _ in headers}
        for pax in (b"x", b"X", b"g"):
            self.assertNotIn(pax, flags, "the template build's .deb payload carries a PAX header dpkg refuses")
        self.assertIn(b"5", flags, "the .deb payload declares no directories")
        self.assertEqual([name for flag, name in headers if flag == b"L"], [LONG_MEMBER.encode("utf-8")])
        self.assertIn(LONG_MEMBER, deb_members)
        self.assertEqual(deb_members[LONG_MEMBER], LONG_BYTES)
        built = app_members(deb_members)
        packaged = [name for name in deb_members if name.startswith("opt/books/") and name.endswith(".lock")]
        self.assertEqual(packaged, ["opt/books/" + lock.name], "the .deb payload lost the 3.14 lock")
        self.assertNotIn("requirements-linux-amd64.txt", built, "the 3.12 list travelled in a 3.14 template kit")
        dependencies = deb_members["opt/books/DEPENDENCIES.md"]
        self.assertIn(b"Ubuntu 26.04", dependencies)
        self.assertIn(b"CPython 3.14", dependencies)
        manifest_out = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest_out["target"]["formats"], ["deb", "lxc"])
        self.assertEqual([entry["name"] for entry in manifest_out["artifacts"]],
                         ["Prepare Books.html", "Books-Ubuntu-26.04.payload", "Books-LXC-26.04.payload"])
        for entry in manifest_out["artifacts"]:
            self.assertEqual(sha256(out / entry["name"]), entry["sha256"], entry["name"])
        files = page_files(html)
        self.assertEqual(sorted(files), ["deb", "lxc"], "the template kit does not offer both formats")
        self.assertEqual(files["lxc"][0], "Books-LXC-26.04.payload")
        self.assertEqual(files["deb"][0], "Books-Ubuntu-26.04.payload")
        self.assertIn('<option value="lxc">Proxmox', html, "the template kit hides the Proxmox option")
        self.assertIn('= ubuntu:26.04', page_control(html)["preinst"])
        self.assertNotIn("python3.12", page_control(html)["control"])

    def test_the_template_gate_uses_the_target_pinned_checksum(self):
        root = self.subtest("gate")
        archive = root / "template.tar.zst"
        archive.write_bytes(b"a shape only for the checksum gate, never the real template\n")
        self.assertIsNone(build.check_template(archive, self.fixture_target(archive)),
                          "the gate refused an archive that matches the target's pinned value")
        with self.assertRaises(ValueError) as refused:
            build.check_template(archive, TARGET_26)  # the canonical target pins the official archive
        self.assertIn("Ubuntu template checksum mismatch", str(refused.exception))
        self.assertEqual(TARGET_26["template_sha512"], build.TEMPLATE_26_SHA512)

    def test_the_template_build_refuses_a_mismatched_archive_before_decompressing_it(self):
        root = self.subtest("mismatch")
        vendor = wheel_vendor(root / "vendor", self.pins(), 314)
        archive = root / "template.tar.zst"
        archive.write_bytes(b"not the pinned official template\n")
        out = root / "kit"
        with self.assertRaises(ValueError) as refused:
            build.build_ubuntu26_template(vendor, archive, out=out, lock=self.lock(root))
        self.assertIn("Ubuntu template checksum mismatch", str(refused.exception))
        self.assertFalse(out.exists(), "a refused template build created its output directory")

    def test_the_template_build_refuses_to_overwrite_an_existing_payload(self):
        for existing in ("Books-Ubuntu-26.04.payload", "Books-LXC-26.04.payload"):
            with self.subTest(payload=existing):
                root = self.subtest("clobber")
                vendor = wheel_vendor(root / "vendor", self.pins(), 314)
                archive = root / "template.tar.zst"
                archive.write_bytes(b"a shape that matches this fixture target's checksum\n")
                out = root / "kit"
                out.mkdir(parents=True)
                already = out / existing
                already.write_bytes(b"an already-built payload\n")
                before = already.read_bytes()
                with self.assertRaises(ValueError) as refused:
                    build.build_ubuntu26_template(vendor, archive, out=out,
                                                  build_target=self.fixture_target(archive),
                                                  lock=self.lock(root))
                self.assertIn("Refusing to overwrite an existing payload", str(refused.exception))
                self.assertEqual(already.read_bytes(), before, "the refusal changed an existing payload")
                other = "Books-LXC-26.04.payload" if existing.startswith("Books-Ubuntu") else "Books-Ubuntu-26.04.payload"
                self.assertFalse((out / other).exists(), "the refusal wrote the other payload")

    def test_the_template_build_uses_the_same_cp314_gate_as_the_deb_only_build(self):
        root = self.subtest("cpgate")
        vendor = wheel_vendor(root / "vendor", self.pins(), 312)  # a 3.12 vendor
        archive = root / "template.tar.zst"
        archive.write_bytes(b"shape only\n")
        out = root / "kit"
        with self.assertRaises(ValueError) as refused:
            build.build_ubuntu26_template(vendor, archive, out=out, lock=self.lock(root))
        message = str(refused.exception)
        self.assertIn("not usable on Ubuntu 26.04 / Python 3.14", message)
        self.assertIn("cp312", message)
        self.assertFalse(out.exists(), "a refused template build created its output directory")

    def test_the_template_build_refuses_an_unreviewed_lock_before_writing(self):
        root = self.subtest("lock")
        pins = self.pins()
        vendor = wheel_vendor(root / "vendor", pins, 314)
        archive = root / "template.tar.zst"
        archive.write_bytes(b"shape only\n")
        out = root / "kit"
        shifted = lock_fixture(root / "shifted.lock", pins)
        shifted.write_text(shifted.read_text(encoding="utf-8").replace(pins[0], "Django==5.2.19"),
                           encoding="utf-8")
        with self.assertRaises(ValueError) as refused:
            build.build_ubuntu26_template(vendor, archive, out=out, lock=shifted)
        self.assertIn("does not match the reviewed Ubuntu 26.04 package set", str(refused.exception))
        self.assertFalse(out.exists(), "a refused template build created its output directory")

    def test_the_deb_only_build_still_writes_only_the_deb(self):
        """The unchanged path: no archive, one payload, no template option, even though the target now
        names a template payload."""
        root = self.subtest("deb-only")
        vendor = wheel_vendor(root / "vendor", self.pins(), 314)
        dest = build.build_ubuntu26(vendor, out=root / "kit", lock=self.lock(root))
        out = dest.parent
        self.assertEqual(sorted(path.name for path in out.iterdir()),
                         ["Books-Ubuntu-26.04.payload", "Prepare Books.html", "manifest.json"])
        self.assertNotIn("Books-LXC-26.04.payload", [path.name for path in out.iterdir()])
        html = (out / "Prepare Books.html").read_text(encoding="utf-8")
        self.assertEqual(sorted(page_files(html)), ["deb"])
        self.assertNotIn('<option value="lxc"', html)


class ApplicationRangeTests(unittest.TestCase):
    """The application range follows the owner's A-2 answer. requirements.txt changed its Python
    comment only: the pins an install would resolve are byte-for-byte what they were."""

    def test_requirements_txt_changed_its_python_comment_only(self):
        text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        comments = [line for line in text.splitlines() if line.startswith("#")]
        pins = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]
        joined = "\n".join(comments)
        self.assertIn(">=3.12,<3.15", joined, "the comment still names the superseded range")
        self.assertIn("A-2", joined)
        self.assertIn("DEC-TECH-003", joined)
        self.assertIn("3.14", joined)
        self.assertIn("3.12", joined)
        self.assertFalse(any("--hash" in line for line in pins),
                         "the application list is not the place a native wheel lock belongs")
        repository = source_repository()
        if repository is None:
            self.skipTest("no readable repository commit for git show")
        try:
            result = subprocess.run(["git", "-c", "safe.directory=" + str(repository), "show",
                                     "HEAD:requirements.txt"], cwd=str(repository),
                                    capture_output=True, text=True, timeout=TIMEOUT)
        except OSError as problem:  # no git here: the comment facts above still hold
            self.skipTest("git is not usable here: " + str(problem))
        if result.returncode != 0:
            self.skipTest("HEAD:requirements.txt is not readable: " + result.stderr.strip())
        prior = [line.strip() for line in result.stdout.splitlines()
                 if line.strip() and not line.startswith("#")]
        self.assertEqual(prior, pins, "requirements.txt changed more than its Python comment")


if __name__ == "__main__":
    unittest.main()
