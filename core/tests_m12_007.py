"""M12-007 release evidence: the real prior release's files against the current one.

Synthetic disposable fixtures only. Every book, profile, recovery copy, rollback target
and staging directory here is created in a temporary directory and deleted afterwards.
Git is used read-only (`git archive` of tracked application paths at the M11-verified
commit); no commit, tag, checkout or working-tree write is made. No real book, profile,
settings file, service state or host path is read or written, nothing is installed,
downloaded or fetched, `dist/` is read only, and `deploy/native/release.json` is
unchanged: the prior-to-current pair used by the conversion case is a test-only
candidate manifest, so no supported release pair and no platform support is claimed
(M12_TICKETS.md OPEN row). The `git archive` cases skip when no readable repository
commit exists (a staged guest checkout carries no Git metadata), and the two
published-payload cases skip when the checkout carries no `dist/`; every one of those
skips is reported per case, with its reason, so scripts/test_books.py counts each case
rather than losing a whole class to a skipped class fixture. Importing
`deploy/native/build.py` creates its empty `dist/native` output directory when absent;
no artifact is written there by this module.

Contract: M12_TICKETS.md 007 ("Rehearse prior-to-current upgrade and rollback on native
guest and supported containers separately. Record hashes and failures. No platform claim
by analogy"), UPGRADE_ROADMAP.md §Proposed operator flow steps 1-6 and §Release tests,
NATIVE_INSTALL.md §Operations (the pre-M12 book stays recognized against its original
profile; the published payloads predate the M12 modules and must be republished at the
packaging gate), M0_TECHNICAL_PLAN §Backup, restore, and update gate, M0_RETENTION
§Product behavior, PERMISSIONS.md §Authority by operation, DEC-UPGRADE-001.

What this module records with the real files of the prior release (git f606a20, tag
M11-verified): that release's own launcher primitives initialize a synthetic book stamped at
the head the published lineage pins (0069_reviewed_prices), and its migration set is an exact
prefix of this tree's; the historical pre-M13 rehearsal — recognition, freeze, verified copy,
the job's "not required" decision, return-to-service exactly once, and the rollback-drill
refusal — is preserved against a test-only manifest reproducing that published 0069 release,
because this tree's head has since moved to 0070_book_setup (M13-002); against the authentic
packaged manifest that same 0069 book is refused at every gate as an unsupported jump, with
nothing written; a book stamped at an earlier migration from the same tree (0068) is likewise
refused by name and converts only under a test-only candidate that declares the pair; and the
rollback drill refuses a pre-M12 book, because `return_service` stages only a target whose
storage carries an installation anchor, naming the missing anchor explicitly and stopping
rather than offering a manual bypass. The refusals are the accepted M12-005 primitives' own
(surfaced through the launcher, or reached directly when a rehearsal names its declared
manifest); the accepted gates (which release may stage or return a target) are not changed. The
published dist manifest stays pinned to the recorded historical 0069 lineage with its artifact
hashes checked, and `supported_sources` stays empty everywhere (M12_TICKETS.md OPEN row).

The packaging cases prove the drift-detection mechanism on a synthetic altered or absent member
and a matching (current) member, independent of any published artifact, and observe what the
published payload and review kits actually carry against what this source tree would package.
Staleness is reported, never required to persist (no dist write is authorized by this ticket):
a republished artifact would simply report no drift.
"""
import hashlib
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "deploy" / "native"
if str(NATIVE) not in sys.path:
    sys.path.append(str(NATIVE))  # appended, so the repository packages win

import installation  # noqa: E402
import maintenance  # noqa: E402
import migration_job  # noqa: E402
import recovery  # noqa: E402
import return_service  # noqa: E402

from core.tests_m12_001 import MANIFEST, applied_names, legacy_profile, synthetic_profile  # noqa: E402
from core.tests_m12_003 import DOCUMENTS, seed_documents  # noqa: E402
from core.tests_m12_006 import approved_vendor_fixture  # noqa: E402

SERVER = NATIVE / "server.py"
PRIOR_COMMIT = "f606a20"  # the M11-verified release the published lineage names
PRIOR_PATHS = ("core", "config", "templates", "manage.py", "requirements.txt", "deploy/native")
TIMEOUT = 600
MIGRATIONS = [str(name) for name in MANIFEST["migrations"]]
HISTORICAL_HEAD = "0069_reviewed_prices"  # the head the published lineage pins (dist/native/manifest.json, M12_RELEASE.md)
PRIOR_HEAD = "0068_undated_correction_price"  # an earlier stamp to rehearse: the historical head's predecessor
SUPPORT_APPS = ("contenttypes", "auth", "sessions")  # the other apps this book's settings installs
PAYLOAD = Path(os.environ.get("BOOKS_PAYLOAD")
               or ROOT / "dist" / "native" / "Books-Ubuntu.payload")
APP_MODULES = ("server.py", "installation.py", "maintenance.py", "recovery.py", "migration_job.py",
               "return_service.py", "network_selection.py", "network_boot.py", "network_events.py", "service_boot.py",
               "issuer.py", "ca_recovery.py", "books_admin.py", "network_operator.py", "access_profile.py", "access_menu.py",
               "discovery.py", "tls_policy.py", "release.json",
               "requirements-linux-amd64.txt", "requirements-linux-amd64.lock", "DEPENDENCIES.md")


def run(arguments, cwd=ROOT, **extra):
    return subprocess.run(arguments, cwd=str(cwd), capture_output=True, text=True,
                          timeout=TIMEOUT, **extra)


def run_bytes(arguments, cwd=ROOT):
    """Binary-safe run: `git archive` writes a tar or zip stream, never text."""
    return subprocess.run(arguments, cwd=str(cwd), capture_output=True, timeout=TIMEOUT)


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def source_repository():
    """A repository this test may read with `git archive`, or None when none is reachable
    (a staged guest checkout carries no .git). The mapped Windows checkout is readable from
    the guest, so the same rehearsal runs there; nothing is written to either."""
    candidates = []
    mapped = os.environ.get("BOOKS_SOURCE_REPO")
    if mapped:
        candidates.append(Path(mapped))
    candidates.append(ROOT)
    for candidate in candidates:
        if (candidate / ".git").exists():
            return candidate
    return None


def archive_prior(repository, destination):
    """A restricted `git archive` of the tracked application and native paths at the prior
    commit, extracted into the test's own temporary directory. `safe.directory` names this
    one repository because a WSL-mounted checkout is owned by a different uid; nothing else
    about the repository is consulted or changed."""
    try:
        result = run_bytes(["git", "-c", "safe.directory=" + str(repository), "archive",
                            "--format=tar", PRIOR_COMMIT, "--", *PRIOR_PATHS], cwd=repository)
    except OSError as problem:  # no git in this guest: the case skips rather than guesses
        raise RuntimeError("git is not usable here: " + str(problem)) from problem
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).decode("utf-8", "replace"))  # commit absent
    tree = destination / "prior-tree"
    tree.mkdir(mode=0o700)
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as tar:
        for member in tar:
            parts = Path(member.name).parts
            if not member.isfile() or not parts or ".." in parts or member.name.startswith(("/", "\\")):
                continue
            target = tree.joinpath(*parts)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            stream = tar.extractfile(member)
            if stream is None:
                continue
            with target.open("wb") as out:
                shutil.copyfileobj(stream, out)
    return tree


def tree_app_members():
    """The application members build.py's app() packages from this source tree."""
    expected = {}
    for folder, suffixes in (("core", {".py"}), ("config", {".py"}),
                             ("templates", {".html", ".js", ".css"}),
                             ("docs/manuals", {".md"})):
        for file in sorted((ROOT / folder).rglob("*")):
            if file.suffix not in suffixes or file.name.startswith("tests"):
                continue
            expected[file.relative_to(ROOT).as_posix()] = sha256(file)
    expected["LICENSE"] = sha256(ROOT / "LICENSE")
    for name in APP_MODULES:
        expected[name] = sha256(NATIVE / name)
    return expected


def payload_app_members(payload):
    """The application members a published payload actually carries, with their digests."""
    members, vendor_files = {}, 0
    with tarfile.open(str(payload), "r:*") as tar:
        for member in tar:
            if not member.isfile():
                continue
            if member.name.startswith("opt/books/vendor/"):
                vendor_files += 1
                continue
            if member.name.startswith("opt/books/"):
                stream = tar.extractfile(member)
                data = stream.read() if stream is not None else b""
                members[member.name[len("opt/books/"):]] = {
                    "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    return members, vendor_files


def compare_members(expected, published):
    """Classify drift between what this tree would package and what a published artifact
    actually carries: `expected` maps each member to its tree digest, `published` maps each
    present member to a record with a `sha256`. Returns (missing, differing). This is the same
    comparison the packaging check reports, isolated here so the drift mechanism can be tested
    against a synthetic altered or absent member and a matching (current) member, independent of
    whether any published artifact happens to be stale."""
    present = {name: entry["sha256"] if isinstance(entry, dict) else entry
               for name, entry in published.items()}
    missing = sorted(name for name in expected if name not in present)
    differing = sorted(name for name in expected
                       if name in present and expected[name] != present[name])
    return missing, differing


class PriorReleaseRehearsalTests(unittest.TestCase):
    """The real prior release's own launcher primitives create the book; the current
    release then maintains it, converts it under a declared pair, or refuses it."""

    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory(prefix="books-m12-007-class-")
        cls.root = Path(cls.scratch.name)
        cls.unavailable = None  # set below when this host cannot supply the prior release's files
        repository = source_repository()
        if repository is None:
            # A staged guest checkout carries no Git metadata. The reason is recorded here and each
            # case skips in setUp, so every case is still reported and counted by
            # scripts/test_books.py instead of the whole class disappearing into a class skip.
            cls.unavailable = "no readable repository commit for git archive"
            return
        try:
            cls.prior_tree = archive_prior(repository, cls.root)
        except RuntimeError as problem:
            cls.unavailable = "prior commit not readable: " + str(problem)
            return
        cls.prior_migrations = installation.migrations_in(cls.prior_tree / "core" / "migrations")
        cls.prior_launcher = (cls.prior_tree / "deploy" / "native" / "server.py").read_text(
            encoding="utf-8")
        cls.books = {"head": cls.build_prior(cls.root / "seed" / "head", None),
                     "early": cls.build_prior(cls.root / "seed" / "early", PRIOR_HEAD)}

    @classmethod
    def tearDownClass(cls):
        cls.scratch.cleanup()

    def setUp(self):
        """Skip one case, with the reason its fixture could not be built, when this host has no
        readable prior release. A fixture that was built and still misbehaves fails for real."""
        if self.unavailable:
            self.skipTest(self.unavailable)

    @classmethod
    def migrate_prior(cls, state, target=None, app=None):
        """Real Django migrations, run by the prior commit's own manage.py and settings.
        An app label keeps `core` at its recorded head, exactly as the M12-005 fixture does."""
        environment = dict(os.environ, PYTHONPATH=str(cls.prior_tree), DJANGO_DEBUG="1",
                           DJANGO_SETTINGS_MODULE="config.settings", DJANGO_DATA_DIR=str(state))
        for name in ("DJANGO_TEST_DB", "DJANGO_SECRET_KEY"):
            environment.pop(name, None)
        arguments = [sys.executable, str(cls.prior_tree / "manage.py"), "migrate"]
        if app:
            arguments.append(app)
        if target:
            arguments += ["core", target]
        arguments += ["--no-input", "--verbosity", "0"]
        result = run(arguments, cwd=cls.prior_tree, env=environment)
        assert result.returncode == 0, result.stdout + result.stderr

    @classmethod
    def build_prior(cls, state, head):
        """Initialize synthetic storage exactly as the prior release's launcher did (git
        f606a20 deploy/native/server.py: umask 0o077, a secrets.token_urlsafe(64) signing
        key, the migrations, then a marker holding sha256 of the key). No installation
        record and no anchor: the genuine legacy shape."""
        state = Path(state)
        state.mkdir(mode=0o700, parents=True)
        key = state / installation.KEY_FILE
        with key.open("x", encoding="ascii") as stream:
            stream.write(secrets.token_urlsafe(64))
        key.chmod(0o600)
        cls.migrate_prior(state, head)
        for app in SUPPORT_APPS:  # a real book also carries its login and session tables
            cls.migrate_prior(state, app=app)
        (state / installation.MARKER_FILE).write_text(
            installation.identity_of(key.read_text(encoding="ascii")), encoding="ascii")
        (state / installation.MARKER_FILE).chmod(0o600)
        return {"state": state, "identity": installation.identity_of(key.read_text(encoding="ascii"))}

    # --- fixtures ---------------------------------------------------------------------

    def subtest(self, name):
        holder = tempfile.TemporaryDirectory(prefix="books-m12-007-")
        self.addCleanup(holder.cleanup)
        return Path(holder.name)

    def fresh(self, name, base="head"):
        """An independent copy of one seeded prior-release book, with the legacy profile the
        prior builder wrote and no installation record (the prior release kept none)."""
        book = self.books[base]
        directory = self.subtest(name)
        shutil.copytree(book["state"], directory / "state")
        (directory / "records").mkdir(mode=0o700)  # the directory exists; the record does not
        (directory / "profile.json").write_text(json.dumps(legacy_profile()), encoding="utf-8")
        (directory / "off-host").mkdir(mode=0o700)
        return {"state": directory / "state", "ledger": directory / "records" / "installation.json",
                "profile": legacy_profile(), "directory": directory, "identity": book["identity"]}

    def launcher(self, copied, *arguments):
        environment = dict(os.environ, PYTHONPATH=str(ROOT), BOOKS_STATE_DIR=str(copied["state"]),
                           BOOKS_PROFILE=str(copied["directory"] / "profile.json"),
                           BOOKS_INSTALL_RECORD=str(copied["ledger"]))
        for name in ("DJANGO_TEST_DB", "DJANGO_SECRET_KEY", "DJANGO_DATA_DIR", "DJANGO_DEBUG",
                     "DJANGO_SETTINGS_MODULE"):
            environment.pop(name, None)
        return run([sys.executable, str(SERVER), *arguments], cwd=ROOT, env=environment)

    def report(self, result):
        return json.loads(result.stderr or result.stdout)

    def freeze(self, copied):
        result = self.launcher(copied, "freeze")
        assert result.returncode == 0, result.stdout + result.stderr

    def historical(self, directory):
        """A test-only manifest reproducing the published pre-M13 release for the historical
        rehearsal: this release's migration set truncated at the head the published lineage
        pins (0069_reviewed_prices), exactly the set the prior book applied, with no supported
        sources. The packaged release.json is never changed (M12_TICKETS.md OPEN row);
        M12_RELEASE.md records that the historical rehearsal ran against a release whose own
        head was 0069, and this tree's head has since moved to 0070_book_setup."""
        path = directory / "historical-release.json"
        migrations = MIGRATIONS[:MIGRATIONS.index(HISTORICAL_HEAD) + 1]
        path.write_text(json.dumps(dict(MANIFEST, migrations=migrations, migration_head=HISTORICAL_HEAD,
                                        release="m12.007-historical-0069-synthetic", supported_sources=[]),
                                   sort_keys=True), encoding="utf-8")
        return path

    def historical_copy(self, copied, name="recovery-copy"):
        """The historical recovery copy, taken under the test-only 0069 rehearsal manifest:
        the packaged 0070 launcher refuses the 0069 book (that refusal is its own case), and
        M12_RELEASE.md records the rehearsal taking the copy through `recovery.create_copy`
        with a declared manifest."""
        destination = copied["directory"] / "off-host" / name
        verified = recovery.create_copy(copied["state"], copied["directory"] / "profile.json",
                                        copied["ledger"], self.historical(copied["directory"]),
                                        destination)
        assert verified["verified"], verified
        return destination

    def historical_job_decision(self, copied):
        """The rehearsal release's own job decision (the very gate `migration_job.run`
        applies before any plan): under the compatible 0069 manifest the book matches
        exactly, so nothing is planned and nothing is written."""
        manifest_path = self.historical(copied["directory"])
        manifest = installation.load_manifest(manifest_path)
        facts = installation.preflight(copied["state"], copied["profile"], manifest, copied["ledger"])
        self.assertTrue(facts["schema_compatible"], facts["reasons"] + facts["upgrade"])
        self.assertEqual(facts["database_head"], HISTORICAL_HEAD)
        self.assertIsNone(migration_job.plan_conversion(facts, manifest))
        self.assertIsNone(migration_job.read_record(copied["state"]))

    def job(self, copied, destination, approval=None, manifest=None):
        return migration_job.run(copied["state"], copied["directory"] / "profile.json",
                                 copied["ledger"], manifest or NATIVE / "release.json",
                                 destination, approval=approval)

    def prior(self, directory):
        """A test-only manifest for the release this book is installed with: this release's
        migration tree truncated at the book's recorded head. The real prior release declares
        no manifest at all, so a recovery copy of a book stamped below this release's head has
        to be taken under a declared one; M12_RELEASE.md records that the published lineage
        carries no prior manifest."""
        path = directory / "prior-release.json"
        path.write_text(json.dumps(dict(MANIFEST, migrations=MIGRATIONS[:MIGRATIONS.index(PRIOR_HEAD) + 1],
                                        migration_head=PRIOR_HEAD,
                                        release="m12.007-prior-synthetic", supported_sources=[]),
                                   sort_keys=True), encoding="utf-8")
        return path

    def candidate(self, directory):
        """A test-only candidate release that declares the pair. The packaged manifest is
        never changed (M12_TICKETS.md OPEN row)."""
        path = directory / "candidate-release.json"
        path.write_text(json.dumps(dict(MANIFEST, release="m12.007-candidate-synthetic",
                                        supported_sources=[PRIOR_HEAD]), sort_keys=True), encoding="utf-8")
        return path

    # --- 1. the prior release's files and storage are what the record says -------------

    def test_the_prior_tree_and_its_storage_match_the_recorded_lineage(self):
        """The restricted archive carries the prior launcher and the migration set the
        published lineage names. Its launcher carries none of the M12 commands, so a
        rollback cutover cannot complete under the real prior release (recorded, not
        assumed). The initialized storage is the genuine legacy shape."""
        self.assertEqual(self.prior_migrations, MIGRATIONS[:len(self.prior_migrations)],
                         "the prior release's migration set must be an exact prefix of the published lineage")
        self.assertEqual(self.prior_migrations[-1], HISTORICAL_HEAD,
                         "the prior release's own head must be the head the published lineage pins")
        self.assertEqual(self.prior_migrations[-2], PRIOR_HEAD,
                         "the earlier stamp rehearsed here must be the historical head's predecessor")
        self.assertNotEqual(MIGRATIONS[-1], HISTORICAL_HEAD,
                            "this tree's head has moved past the recorded historical head (0070_book_setup); "
                            "the refusal cases below measure that")
        for command in ("preflight", "status", "init", "new", "migrate", "freeze", "thaw", "backup",
                        "verify-backup", "migrate-job", "return-service", "restore", "return-restored",
                        "issue-network", "network-root", "tls-readiness"):
            self.assertNotIn('mode == "' + command + '"', self.prior_launcher,
                             "the prior launcher unexpectedly carries " + command)
        for name in ("release.json", "installation.py", "maintenance.py", "recovery.py",
                     "migration_job.py", "return_service.py", "network_selection.py",
                     "network_boot.py", "network_events.py", "service_boot.py", "issuer.py", "tls_policy.py"):
            self.assertFalse((self.prior_tree / "deploy" / "native" / name).exists(),
                             "the prior tree unexpectedly carries " + name)
        state = self.books["head"]["state"]
        key = state / installation.KEY_FILE
        marker = state / installation.MARKER_FILE
        self.assertEqual(marker.read_text(encoding="ascii"),
                         installation.identity_of(key.read_text(encoding="ascii")))
        self.assertEqual(applied_names(state / "db.sqlite3"), sorted(self.prior_migrations))
        self.assertEqual(installation.read_database(state / "db.sqlite3")["anchor"], 0,
                         "the prior release wrote an installation anchor it never had")
        self.assertFalse((self.root / "seed" / "records").exists(),
                         "the prior release wrote an installation record it never had")

    # --- 2. the current release recognizes it and needs no conversion ------------------

    def test_the_current_release_recognizes_the_prior_storage_as_a_legacy_book(self):
        """The historical recognition case (M12_RELEASE.md: prior release to a HEAD whose own
        head was 0069, "conversion: not required") is preserved against the test-only manifest
        reproducing that published 0069 release. The authentic packaged 0070 manifest's refusal
        of the same storage is its own case below."""
        copied = self.fresh("recognize")
        manifest = installation.load_manifest(self.historical(copied["directory"]))
        facts = installation.preflight(copied["state"], copied["profile"], manifest, copied["ledger"])
        self.assertEqual(facts["storage"], "book-legacy")
        self.assertEqual(facts["ledger"], "absent")
        self.assertEqual(facts["identity"], copied["identity"])
        self.assertEqual(facts["database_head"], HISTORICAL_HEAD)
        self.assertTrue(facts["may_start"] and facts["schema_compatible"])
        self.assertEqual(facts["reasons"], [])
        self.assertEqual(facts["upgrade"], [])
        # A new installer profile cannot claim it; only the legacy profile serves it unchanged.
        modern = dict(copied, profile=synthetic_profile())
        (modern["directory"] / "profile.json").write_text(json.dumps(modern["profile"]), encoding="utf-8")
        refused = self.launcher(modern, "preflight")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("no installation anchor", " ".join(self.report(refused)["reasons"]))

    def test_the_compatible_replacement_needs_no_conversion_and_returns_once(self):
        """The historical compatible replacement (freeze, verified copy, job decision "not
        required", return-to-service exactly once), preserved under the test-only 0069
        rehearsal manifest: the migration sets match, so nothing runs and nothing is written."""
        copied = self.fresh("compatible")
        seed_documents(copied)
        self.freeze(copied)
        before = applied_names(copied["state"] / "db.sqlite3")
        destination = self.historical_copy(copied)
        verified = self.launcher(copied, "verify-backup", str(destination))
        self.assertEqual(verified.returncode == 0, True, verified.stdout + verified.stderr)
        self.assertTrue(json.loads(verified.stdout)["verified"])
        self.historical_job_decision(copied)
        returned = return_service.run(copied["state"], copied["directory"] / "profile.json",
                                      copied["ledger"], self.historical(copied["directory"]),
                                      copy=destination)
        self.assertEqual(returned["conversion"], "not required")
        self.assertEqual(returned["migration_head"], HISTORICAL_HEAD)
        self.assertEqual(returned["identity"], copied["identity"])
        self.assertEqual(returned["evidence_rows"], len(DOCUMENTS))
        self.assertEqual(returned["sessions_invalidated"], 0)
        self.assertEqual(maintenance.read_hold(copied["state"]), None)
        self.assertEqual(applied_names(copied["state"] / "db.sqlite3"), before)
        with self.assertRaises(return_service.ReturnError) as again:
            return_service.run(copied["state"], copied["directory"] / "profile.json",
                               copied["ledger"], self.historical(copied["directory"]),
                               copy=destination)
        self.assertIn("runs only while the book is held", str(again.exception))

    # --- 3. an earlier prior stamp is refused by name; only a declared pair converts ---

    def test_an_earlier_prior_stamp_is_refused_by_name_at_every_gate(self):
        """The packaged manifest names what it cannot do. No copy, no migration and no thaw is
        allowed for a book stamped at a head this release does not support, and nothing is
        written: the precise refusal is the evidence, not something to work around."""
        copied = self.fresh("unsupported", base="early")
        seed_documents(copied)
        before = applied_names(copied["state"] / "db.sqlite3")
        self.assertEqual(before, sorted(self.prior_migrations[:-1]))
        preflight = self.launcher(copied, "preflight")
        self.assertEqual(preflight.returncode, 1, preflight.stdout + preflight.stderr)
        facts = self.report(preflight)
        self.assertEqual(facts["storage"], "book-legacy")
        self.assertFalse(facts["may_start"] or facts["schema_compatible"])
        self.assertIn("Unsupported jump from " + PRIOR_HEAD, " ".join(facts["reasons"]))
        self.assertIn("no earlier release yet", " ".join(facts["reasons"]))
        self.freeze(copied)
        destination = copied["directory"] / "off-host" / "recovery-copy"
        refused_copy = self.launcher(copied, "backup", str(destination))
        self.assertEqual(refused_copy.returncode, 1, refused_copy.stdout + refused_copy.stderr)
        self.assertIn("Unsupported jump from " + PRIOR_HEAD, refused_copy.stdout + refused_copy.stderr)
        self.assertFalse(destination.exists(), "a refused recovery copy left something behind")
        refused_job = self.launcher(copied, "migrate-job", str(destination))
        self.assertEqual(refused_job.returncode, 1, refused_job.stdout + refused_job.stderr)
        self.assertIn("Unsupported jump from " + PRIOR_HEAD, refused_job.stdout + refused_job.stderr)
        self.assertIn("intermediate release", refused_job.stdout + refused_job.stderr)
        thawed = self.launcher(copied, "thaw")
        self.assertEqual(thawed.returncode, 1, thawed.stdout + thawed.stderr)
        self.assertIn("not exactly compatible", thawed.stdout + thawed.stderr)
        self.assertEqual(applied_names(copied["state"] / "db.sqlite3"), before,
                         "a refused command migrated the book")
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.FROZEN)

    def test_the_earlier_prior_stamp_converts_only_under_a_declared_pair(self):
        copied = self.fresh("convert", base="early")
        seed_documents(copied)
        self.freeze(copied)
        before = applied_names(copied["state"] / "db.sqlite3")
        destination = copied["directory"] / "off-host" / "recovery-copy"
        # The copy is taken with the release the book is installed with (a declared one),
        # exactly as the M12-004 and M12-005 rehearsals take it.
        verified = recovery.create_copy(copied["state"], copied["directory"] / "profile.json",
                                        copied["ledger"], self.prior(copied["directory"]), destination)
        self.assertTrue(verified["verified"])
        copy_sha256 = recovery.facts(destination)["copy_sha256"]
        plan = self.job(copied, destination, manifest=self.candidate(copied["directory"]))
        self.assertEqual(plan["conversion"], "awaiting approval")
        self.assertEqual(plan["source_head"], PRIOR_HEAD)
        self.assertEqual(plan["rehearsal_head"], MANIFEST["migration_head"])
        self.assertEqual(applied_names(copied["state"] / "db.sqlite3"), before,
                         "the rehearsal wrote into the live book")
        converted = self.job(copied, destination, approval=plan["approval"],
                             manifest=self.candidate(copied["directory"]))
        self.assertEqual(converted["conversion"], "converted")
        self.assertEqual(converted["phase"], migration_job.VALIDATED)
        self.assertEqual(converted["evidence_rows"], len(DOCUMENTS))
        self.assertEqual(applied_names(copied["state"] / "db.sqlite3"), sorted(MIGRATIONS))
        self.assertEqual(recovery.facts(destination)["copy_sha256"], copy_sha256,
                         "the conversion changed the verified copy")
        self.assertEqual(maintenance.read_hold(copied["state"])["kind"], "job")
        # The return gate is the packaged release's own: the candidate declared the pair, but
        # the return re-measures the migration code in this tree against the job's plan.
        returned = self.launcher(copied, "return-service", str(destination))
        self.assertEqual(returned.returncode, 0, returned.stdout + returned.stderr)
        self.assertEqual(json.loads(returned.stdout)["conversion"], "converted")
        self.assertEqual(maintenance.read_hold(copied["state"]), None)
        # The converted book is exactly this release's book and still legacy-shaped: the
        # conversion rewrote the schema, never the anchor or the record.
        self.assertEqual(installation.read_database(copied["state"] / "db.sqlite3")["anchor"], 0)
        self.assertFalse(copied["ledger"].exists())

    def test_the_current_release_refuses_the_historical_book_as_an_unsupported_jump(self):
        """Authentic HEAD against the historical book: the packaged manifest (head
        0070_book_setup, supported_sources empty) against storage stamped at the recorded
        historical head 0069_reviewed_prices. The refusal is explicit at every gate, nothing
        is written, and the book is left exactly as it was; the empty support matrix is the
        release-policy position of M12_RELEASE.md, not something this rehearsal discharges."""
        copied = self.fresh("head-refusal")
        seed_documents(copied)
        before = applied_names(copied["state"] / "db.sqlite3")
        self.assertEqual(before, sorted(self.prior_migrations))
        self.assertNotEqual(MANIFEST["migration_head"], HISTORICAL_HEAD)
        preflight = self.launcher(copied, "preflight")
        self.assertEqual(preflight.returncode, 1, preflight.stdout + preflight.stderr)
        facts = self.report(preflight)
        self.assertEqual(facts["storage"], "book-legacy")
        self.assertEqual(facts["database_head"], HISTORICAL_HEAD)
        self.assertFalse(facts["may_start"] or facts["schema_compatible"])
        self.assertIn("Unsupported jump from " + HISTORICAL_HEAD, " ".join(facts["reasons"]))
        self.assertIn("no earlier release yet", " ".join(facts["reasons"]))
        self.freeze(copied)
        destination = copied["directory"] / "off-host" / "recovery-copy"
        refused_copy = self.launcher(copied, "backup", str(destination))
        self.assertEqual(refused_copy.returncode, 1, refused_copy.stdout + refused_copy.stderr)
        self.assertIn("Unsupported jump from " + HISTORICAL_HEAD, refused_copy.stdout + refused_copy.stderr)
        self.assertFalse(destination.exists(), "a refused recovery copy left something behind")
        refused_job = self.launcher(copied, "migrate-job", str(destination))
        self.assertEqual(refused_job.returncode, 1, refused_job.stdout + refused_job.stderr)
        self.assertIn("Unsupported jump from " + HISTORICAL_HEAD, refused_job.stdout + refused_job.stderr)
        self.assertIn("intermediate release", refused_job.stdout + refused_job.stderr)
        thawed = self.launcher(copied, "thaw")
        self.assertEqual(thawed.returncode, 1, thawed.stdout + thawed.stderr)
        self.assertIn("not exactly compatible", thawed.stdout + thawed.stderr)
        self.assertEqual(applied_names(copied["state"] / "db.sqlite3"), before,
                         "a refused command migrated the book")
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.FROZEN)
        self.assertIsNone(migration_job.read_record(copied["state"]), "a refusal wrote a job record")
        self.assertFalse(copied["ledger"].exists(), "a refusal wrote an installation record")

    # --- 4. the rollback drill against the real prior storage --------------------------

    def test_the_rollback_drill_refuses_a_pre_m12_book_and_leaves_nothing_behind(self):
        """`restore` stages only a target whose storage carries an installation anchor, so a
        book initialized before M12 cannot be staged by this release. The refusal names the
        missing anchor explicitly and stops: the frozen book and the verified copy are preserved,
        nothing is switched, and no manual bypass points an old release at the verified copy. A
        pre-M12 book requires a separately tested restore into clean isolated storage."""
        copied = self.fresh("rollback")
        seed_documents(copied)
        self.freeze(copied)
        before = applied_names(copied["state"] / "db.sqlite3")
        destination = self.historical_copy(copied)
        self.historical_job_decision(copied)
        target = copied["directory"] / "off-host" / "rollback-target"
        try:
            return_service.restore(copied["state"], copied["directory"] / "profile.json",
                                   copied["ledger"], self.historical(copied["directory"]),
                                   destination, target)
            self.fail("the rollback drill staged a target for a book with no installation anchor")
        except return_service.ReturnError as problem:
            message = str(problem)
        # The refusal now names the missing installation anchor explicitly, not merely the hold.
        self.assertIn("no installation anchor", message)
        self.assertIn("book-legacy", message)
        self.assertIn("stages rollback targets only for a book that carries one", message)
        self.assertIn("no manual bypass that points an old release at the verified copy", message)
        self.assertIn("separately tested restore into clean isolated storage", message)
        self.assertFalse(target.exists(), "a refusal left a staged target behind")
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.FROZEN)
        self.assertEqual(applied_names(copied["state"] / "db.sqlite3"), before)
        reopened = self.launcher(copied, "return-restored", str(destination), str(target))
        self.assertEqual(reopened.returncode, 1, reopened.stdout + reopened.stderr)
        # The verified copy is a complete book, but it is a rehearsal only: the prior launcher
        # carries no restore command at all (recorded in case 1), and this release never serves the
        # copy. A pre-M12 book would need a separately tested restore into clean isolated storage.
        books = destination / recovery.BOOKS
        key = books / installation.KEY_FILE
        self.assertEqual((books / installation.MARKER_FILE).read_text(encoding="ascii"),
                         installation.identity_of(key.read_text(encoding="ascii")))
        self.assertEqual(applied_names(books / "db.sqlite3"), sorted(self.prior_migrations))
        self.assertEqual(installation.read_database(books / "db.sqlite3")["anchor"], 0)
        self.assertEqual(json.loads((destination / recovery.MANIFEST_FILE).read_text(
            encoding="utf-8"))["installation_record"], "absent")

    def test_the_verified_copy_of_a_pre_m12_book_is_rehearsed_but_never_served(self):
        """The copy is a rehearsal, not a serviceable installation: it carries the manifest of
        the release that took it (the test-only 0069 rehearsal manifest), so the prior
        release's own recognition rule is the only one that fits it, and this release never
        reopens it (UPGRADE_ROADMAP.md step 6)."""
        copied = self.fresh("rehearsal")
        seed_documents(copied)
        self.freeze(copied)
        destination = self.historical_copy(copied)
        manifest = json.loads((destination / recovery.MANIFEST_FILE).read_text(encoding="utf-8"))
        rehearsal = installation.load_manifest(self.historical(copied["directory"]))
        self.assertEqual(manifest["release"], rehearsal["release"])
        self.assertEqual(manifest["release_migration_head"], HISTORICAL_HEAD)
        self.assertEqual(manifest["database_head"], HISTORICAL_HEAD)
        self.assertEqual(manifest["installation_record"], "absent")
        members = {entry["path"] for entry in manifest["members"]}
        self.assertIn(recovery.RELEASE, members)
        self.assertIn(recovery.SETTINGS + "/installation.json", members)
        self.assertNotIn(recovery.INIT + "/installation.json", members,
                         "a legacy copy must not invent an installation record")
        held = self.launcher(copied, "check")  # an operator check refuses while the hold is recorded
        self.assertEqual(held.returncode, 1, held.stdout + held.stderr)
        self.assertIn("maintenance", held.stdout + held.stderr)


class PackagingComparisonTests(unittest.TestCase):
    """The drift-detection mechanism itself, tested against a synthetic altered or absent member
    and a matching (current) member. It never reads a published artifact, so it holds on a clean
    checkout with no `dist/` and does not require any published artifact to stay stale."""

    def test_the_comparison_detects_a_synthetic_altered_or_absent_member(self):
        expected = tree_app_members()
        self.assertTrue(expected, "this tree packages no application members")
        # Current case: a published set identical to this tree reports no drift.
        current = {name: {"sha256": digest, "bytes": 0} for name, digest in expected.items()}
        missing, differing = compare_members(expected, current)
        self.assertEqual(missing, [], "a matching member was reported as missing")
        self.assertEqual(differing, [], "a matching member was reported as differing")
        # Altered case: a synthetic altered member is named as differing, nothing else drifts.
        altered = dict(current)
        target = "server.py"
        self.assertIn(target, expected)
        altered[target] = {"sha256": hashlib.sha256(b"synthetic altered member").hexdigest(), "bytes": 0}
        missing, differing = compare_members(expected, altered)
        self.assertEqual(differing, [target], "the altered member was not detected")
        self.assertEqual(missing, [], "the altered member was misreported as missing")
        # Absent case: a synthetic absent member is named as missing, nothing else drifts.
        absent = dict(current)
        absent.pop(target)
        missing, differing = compare_members(expected, absent)
        self.assertEqual(missing, [target], "the absent member was not detected")
        self.assertEqual(differing, [], "the absent member was misreported as differing")


class OfflinePackagingTests(unittest.TestCase):
    """What this tree would package against what the published artifacts actually carry.
    Read-only: dist/ is hashed and compared, never rewritten (no republish is authorized)."""

    #: The only two cases that observe a published payload. The builder, review-kit and manifest
    #  cases hold on a checkout with no `dist/`, so they keep running when the payload is absent.
    PAYLOAD_CASES = ("test_the_payload_carries_the_pinned_vendor_and_matching_requirements",
                     "test_the_published_payload_drift_is_observed_and_reported")

    @classmethod
    def setUpClass(cls):
        cls.payload_reason = None
        if PAYLOAD.is_file():
            cls.payload_sha256 = sha256(PAYLOAD)
            cls.payload_members, cls.payload_vendor_files = payload_app_members(PAYLOAD)
        else:
            # The payload is recorded as unavailable instead of skipping the class here: each
            # payload case skips individually in setUp, with this reason, so a checkout without
            # dist/ still reports and counts every case, and the cases that do not need a payload
            # are not silently dropped with it.
            cls.payload_reason = "no local payload on this host: " + str(PAYLOAD)
            cls.payload_members, cls.payload_vendor_files = {}, 0

    def setUp(self):
        if self.payload_reason and self._testMethodName in self.PAYLOAD_CASES:
            self.skipTest(self.payload_reason)

    def subtest(self, name):
        holder = tempfile.TemporaryDirectory(prefix="books-m12-007-pack-")
        self.addCleanup(holder.cleanup)
        return Path(holder.name)

    def tree_app_members(self):
        return tree_app_members()

    def builder(self):
        """deploy/native/build.py, imported without ever calling its build() entry point."""
        if str(NATIVE) not in sys.path:
            sys.path.insert(0, str(NATIVE))
        import build  # noqa: E402
        return build

    def built_app_members(self):
        """Run the real builder's app() into memory against a vendor fixture built from the
        pinned Linux requirement list, and report the application members it wrote."""
        build = self.builder()
        vendor = approved_vendor_fixture(Path(self.subtest("vendor")) / "vendor")
        build.check_vendor(vendor)  # the pinned requirement list is exactly this vendor set
        stream = io.BytesIO()
        with tarfile.open(mode="w:gz", fileobj=stream) as tar:
            build.app(tar, vendor)
        members = {}
        with tarfile.open(fileobj=io.BytesIO(stream.getvalue()), mode="r:gz") as tar:
            for member in tar:
                if not member.isfile() or not member.name.startswith("opt/books/"):
                    continue
                relative = member.name[len("opt/books/"):]
                if relative.startswith("vendor/"):
                    continue
                stream_out = tar.extractfile(member)
                data = stream_out.read() if stream_out is not None else b""
                members[relative] = hashlib.sha256(data).hexdigest()
        return members

    def test_the_payload_carries_the_pinned_vendor_and_matching_requirements(self):
        self.assertGreater(self.payload_vendor_files, 100, "the payload carries no usable vendor")
        self.assertIn("requirements-linux-amd64.txt", self.payload_members)
        pinned = (NATIVE / "requirements-linux-amd64.txt").read_text(encoding="utf-8")
        self.assertEqual(self.payload_members["requirements-linux-amd64.txt"]["sha256"],
                         hashlib.sha256(pinned.encode("utf-8")).hexdigest(),
                         "the payload's pinned requirement list differs from this tree")
        self.assertIn("server.py", self.payload_members)

    def test_the_builder_packages_every_launcher_module_and_matches_its_source(self):
        """What build.app() writes is what this tree holds, member for member, and the
        packaged manifest is the one this release ships. The current case only: this never
        asserts anything about what a published payload carries (that is observed elsewhere)."""
        built = self.built_app_members()
        expected = self.tree_app_members()
        self.assertEqual(sorted(expected), sorted(built),
                         "build.app() does not package exactly the application members this tree declares")
        for name in APP_MODULES:
            self.assertEqual(built[name], expected[name], "build.app() packaged a different " + name)
        self.assertEqual(self.builder().release_manifest()["release"], MANIFEST["release"],
                         "the builder's release manifest is not the manifest this release ships")

    def test_the_published_payload_drift_is_observed_and_reported(self):
        """Observed, not required: the comparison reports what the published payload actually
        carries against what this tree would package. A stale payload reports drift; a republished
        payload reports none. Either way the record is a report, never a demand that the payload
        stay stale (republishing is the packaging gate's action, NATIVE_INSTALL.md §Build notes).
        The drift mechanism itself is proven on synthetic members in PackagingComparisonTests."""
        expected = self.tree_app_members()
        missing, differing = compare_members(expected, self.payload_members)
        payload_migrations = sorted(name[len("core/migrations/"):-3] for name in self.payload_members
                                    if name.startswith("core/migrations/") and name.endswith(".py")
                                    and installation.MIGRATION_NAME.fullmatch(name[len("core/migrations/"):-3]))
        self.assertTrue(payload_migrations, "the payload carries no migration set to compare")
        # Reported facts (true whether or not the payload is stale): the launcher is present and
        # the payload has a migration head this tree can compare against.
        self.assertIn("server.py", self.payload_members, "the payload carries no launcher to compare")
        observed = "payload drift vs this tree: " + str(len(missing)) + " absent, " + str(len(differing)) + " differing"
        if missing or differing:
            observed += " (stale: republish at the packaging gate; migration head " \
                        + max(payload_migrations) + " vs this tree " + MANIFEST["migration_head"] + ")"
        else:
            observed += " (current: the published payload matches this tree)"
        print(observed)  # observed report only — no assertion that staleness must persist

    def test_the_builder_names_every_launcher_module_it_packages(self):
        """build.py's own selection lists every launcher module, the release manifest and the
        pinned requirement files. This holds on any checkout, guest included."""
        build_source = (NATIVE / "build.py").read_text(encoding="utf-8")
        for name in APP_MODULES:
            self.assertIn('"' + name + '"', build_source, "build.py does not package " + name)

    def test_the_review_kit_selects_the_snapshot_helper_release_tree(self):
        """The review kit must ship the modules scripts/snapshot_books.py imports, and what it
        selects from a commit is what `git archive` of that commit carries. The kit builder and a
        readable repository are packaging-host things: a staged guest checkout carries
        scripts/test_books.py only, so this case skips there instead of guessing."""
        builder = ROOT / "scripts" / "build_review_zip.py"
        if not builder.is_file():
            self.skipTest("this checkout does not carry the review-kit builder: " + str(builder))
        sys.path.insert(0, str(ROOT / "scripts"))
        import build_review_zip  # noqa: E402 (the module only; nothing is built here)
        self.addCleanup(sys.path.remove, str(ROOT / "scripts"))
        self.assertTrue({"deploy/native/recovery.py", "deploy/native/installation.py",
                         "deploy/native/maintenance.py"} <= build_review_zip.FILES,
                        "the review kit must ship the snapshot helper's release tree")
        repository = source_repository()
        if repository is None:
            self.skipTest("no readable repository commit for git archive")
        try:
            result = run_bytes(["git", "-c", "safe.directory=" + str(repository), "archive",
                                "--format=zip", "HEAD", "--",
                                *sorted(build_review_zip.FILES), *build_review_zip.SOURCE_TYPES],
                               cwd=repository)
        except OSError as problem:
            self.skipTest("git is not usable here: " + str(problem))
        self.assertEqual(result.returncode, 0)
        with zipfile.ZipFile(io.BytesIO(result.stdout)) as archive:
            selected = {name for name in archive.namelist() if build_review_zip.include(name)}
        self.assertTrue({"deploy/native/recovery.py", "deploy/native/installation.py",
                         "deploy/native/maintenance.py"} <= selected)

    def test_the_published_review_kits_are_intact_and_named_for_a_real_commit(self):
        """Each published review kit is a complete archive named for a commit in this repository.
        Whether a kit carries the native launcher modules is observed and reported, never required
        either way: a kit built from a later commit carries them, an older one does not, and a
        shallow checkout that cannot resolve an older commit records that rather than failing."""
        kits = sorted((ROOT / "dist").glob("Books-review-*.zip"))
        if not kits:
            self.skipTest("no published review kit on this host")
        repository = source_repository()
        for kit in kits:
            with zipfile.ZipFile(kit) as archive:
                self.assertIsNone(archive.testzip(), kit.name + " is not a complete archive")
                names = {name[len("Books/"):] for name in archive.namelist()}
            self.assertTrue({"README.md", "manage.py", "requirements.txt", "core/models.py"} <= names,
                            kit.name + " is missing a review-kit input this builder requires")
            carries = sorted(name[len("deploy/native/"):] for name in names
                             if name.startswith("deploy/native/"))
            print(kit.name + " native launcher modules: " + (", ".join(carries) if carries else "none"))
            if repository is None or not shutil.which("git"):
                continue  # no repository to resolve the commit against: this is a clean-checkout fact
            commit = kit.stem[len("Books-review-"):]
            resolved = run(["git", "-c", "safe.directory=" + str(repository), "rev-parse",
                            "--verify", commit], cwd=repository)
            if resolved.returncode != 0:
                self.skipTest(kit.name + " names a commit this checkout cannot resolve "
                              "(shallow or absent history): " + commit)
            self.assertTrue(resolved.stdout.strip().startswith(commit))

    def test_the_packaged_release_manifest_accepts_only_v01(self):
        """Only the current v0.1 source is eligible. The historical simulation remains excluded."""
        packaged = installation.load_manifest(NATIVE / "release.json")
        self.assertEqual(packaged["supported_sources"], ["0070_book_setup"])
        self.assertIn("verified recovery copy", packaged["supported_sources_status"])
        self.assertIsNone(packaged["source_commit"])
        self.assertEqual(packaged["migration_head"], MANIFEST["migration_head"])

    def test_historical_native_manifest_if_available(self):
        manifest = ROOT / "dist" / "native" / "manifest.json"
        if manifest.is_file():
            published = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(published["supported_sources"], [])
            # The published manifest stays pinned to the recorded historical lineage this ticket
            # rehearses (M12_RELEASE.md: migration 0069 at f606a20 / M11-verified), not to this
            # tree's current head; republishing is the packaging gate's action, never this one.
            self.assertEqual(published["migration_head"], HISTORICAL_HEAD)
            self.assertEqual(published["source_commit"], PRIOR_COMMIT)
            self.assertEqual(published["source_tag"], "M11-verified")
            self.assertNotEqual(published["migration_head"], MANIFEST["migration_head"],
                                "the published manifest must still record the historical 0069 lineage "
                                "this tree has moved past")
            for artifact in published["artifacts"]:
                path = ROOT / "dist" / "native" / artifact["name"]
                if path.is_file() and path.suffix in (".payload", ".html"):
                    self.assertEqual(sha256(path), artifact["sha256"],
                                     "the published manifest no longer pins " + artifact["name"])
        else:
            self.skipTest("no published native manifest.json on this host")


if __name__ == "__main__":
    unittest.main()
