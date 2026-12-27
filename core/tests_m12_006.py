"""M12-006 container reference: the offline staging gate and the real launcher entrypoint
against the mount layout the reference declares.

Synthetic disposable fixtures only. Every book, profile, installation record, staging context,
vendor fixture and mount directory here is created in a temporary directory and deleted
afterwards. No real book, profile, settings file, service state or host path is read or written;
nothing is installed or downloaded; no container engine, daemon, image pull, image build or
network access is attempted by this suite (deploy/container/README.md
§Engine availability). The pinned vendor used for staging is the local approved set already
built offline; the checked-in payload is read only. These tests run without an engine. Nothing here is a
container support claim, a built-image claim or a supported-release-pair claim
(M12_TICKETS.md OPEN row).

The printed operator plan is checked as text and never executed: two distinct pinned images, with
the prior release running the freeze, the backup and the backup verification against the old book
and only the candidate preflighting, planning, converting and returning it to service; the migration
plan before the approved conversion, the approved conversion used only when that plan requests
approval and skipped when the plan reports no conversion required, and a plan that errors stopping
the flow; a never-pull flag on every run for either engine; the named volumes inspected before a
replacement touches the book; a `--rm` serving container stopped once and never removed twice; and a
rollback that stages only after the service is confirmed still stopped, reopened by the matching
prior release alone (deploy/native/return_service.py §return-restored).

Contract: M12_TICKETS.md 006 ("In disposable supported engines replace a pinned image offline,
reject absent volume and competing writer. Keep OS and operator credentials outside app. Record
unavailable engines explicitly"), UPGRADE_ROADMAP.md §Owner experience and §Persistent
installation ("Only one instance owns the writable book", "Missing, empty, wrong or incomplete
replacement storage must stop with recovery guidance", "Require explicit first initialization
for a new container"), M0_TECHNICAL_PLAN §Stack and deployment and §Backup, restore, and update
gate ("apply the update with pinned packages or images"), M0_RETENTION §Product behavior,
PERMISSIONS.md §Authority by operation, DEC-UPGRADE-001.
"""
import hashlib
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import tarfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "deploy" / "native"
CONTAINER = ROOT / "deploy" / "container"
if str(NATIVE) not in sys.path:
    sys.path.append(str(NATIVE))  # appended, so the repository packages win

import build  # noqa: E402  (imported, never its template entry point)
import installation  # noqa: E402
import maintenance  # noqa: E402

from core.tests_m12_001 import MANIFEST, legacy_profile, synthetic_profile  # noqa: E402

SERVER = NATIVE / "server.py"
STAGE = CONTAINER / "stage.py"
CONTAINERFILE = CONTAINER / "Containerfile"
COMPOSE = CONTAINER / "compose.example.yaml"
REFERENCE = CONTAINER / "README.md"
PAYLOAD = Path(os.environ.get("BOOKS_PAYLOAD")
               or ROOT / "dist" / "native" / "Books-Ubuntu.payload")  # the local approved vendor
TIMEOUT = 600
BASE_PINNED = "ubuntu@sha256:" + "1" * 64  # a fixture-shaped reference, not a real digest claim
IMAGE_PINNED = "sha256:" + "2" * 64  # likewise: the operator supplies the real value
PRIOR_PINNED = "registry.invalid/books@sha256:" + "3" * 64  # the release now serving the book
REQUIREMENTS = [line.strip() for line in
                (NATIVE / "requirements-linux-amd64.txt").read_text().splitlines() if line.strip()]
# The launcher modules the packaged layout copies to the application root: a static mirror of
# deploy/native/build.py LAUNCHER. OPERATOR_FILES are the three operator files staging stages
# beside them at the same root, and
# APP_ROOT is the staged application prefix. test_the_launcher_lists_do_not_drift fails if the
# native launcher list, deploy/container/stage.py APP_MODULES or this mirror diverge.
PACKAGED_MODULES = ("server.py", "installation.py", "maintenance.py", "recovery.py",
                    "migration_job.py", "return_service.py", "network_selection.py",
                    "network_boot.py", "network_events.py", "service_boot.py", "issuer.py",
                    "ca_recovery.py", "books_admin.py", "network_operator.py", "access_profile.py",
                    "access_menu.py", "discovery.py", "tls_policy.py", "release.json")
OPERATOR_FILES = ("requirements-linux-amd64.txt", "requirements-linux-amd64.lock", "DEPENDENCIES.md")
APP_ROOT = "opt/books/"


def run(arguments, cwd=ROOT, **extra):
    return subprocess.run(arguments, cwd=str(cwd), capture_output=True, text=True,
                          timeout=TIMEOUT, **extra)


def approved_vendor_fixture(root):
    """A vendor directory whose distribution set is exactly the pinned approved list, built
    from tiny metadata stubs so the staging gate can be exercised without a 30 MB payload."""
    root = Path(root)
    root.mkdir(mode=0o700)
    for line in REQUIREMENTS:
        name, version = line.split("==")
        info = root / (name + "-" + version + ".dist-info")
        info.mkdir(mode=0o700)
        (info / "METADATA").write_text("Metadata-Version: 2.1\nName: " + name + "\nVersion: "
                                       + version + "\n", encoding="utf-8")
        (info / "RECORD").write_text("", encoding="utf-8")
    (root / "django").mkdir(mode=0o700)
    (root / "django" / "__init__.py").write_text("", encoding="utf-8")
    return root


def synthetic_payload(path, members):
    """A small local payload archive in the packaged layout, for the staging refusals."""
    path = Path(path)
    with tarfile.open(str(path), "w:gz") as tar:
        for name, data in sorted(members.items()):
            if isinstance(data, tuple):  # (symlink target,) - an unsafe member
                info = tarfile.TarInfo(name)
                info.type, info.linkname = tarfile.SYMTYPE, data[0]
                tar.addfile(info)
                continue
            info = tarfile.TarInfo(name)
            data = data.encode("utf-8") if isinstance(data, str) else data
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


class ContainerStagingTests(unittest.TestCase):
    """deploy/container/stage.py, run as the operator runs it."""

    def subtest(self, name):
        holder = tempfile.TemporaryDirectory(prefix="books-m12-006-" + name + "-")
        self.addCleanup(holder.cleanup)
        return Path(holder.name)

    def vendor(self, name="vendor"):
        return approved_vendor_fixture(self.subtest(name) / "vendor")

    def stage(self, out, base=BASE_PINNED, **sources):
        arguments = [sys.executable, str(STAGE), "stage", "--out", str(out)]
        if "payload" in sources:
            arguments += ["--payload", str(sources["payload"])]
        if "vendor" in sources:
            arguments += ["--vendor", str(sources["vendor"])]
        if base is not None:
            arguments += ["--base", str(base)]
        return run(arguments)

    def record(self, context):
        return json.loads((Path(context) / "staged.json").read_text(encoding="utf-8"))

    # --- the pinned base gate -----------------------------------------------------------

    def test_staging_refuses_an_unpinned_or_absent_base(self):
        for base in ("python:3.12", "docker.io/library/ubuntu:24.04", "books:latest", "", None):
            with self.subTest(base=base):
                context = self.subtest("base") / "context"
                result = self.stage(context, base=base, vendor=self.vendor())
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("Staging stopped", result.stderr)
                self.assertIn("base image", result.stderr)
                self.assertFalse((context / "staged.json").exists())

    def test_staging_refuses_to_invent_a_digest_for_the_replacement_image(self):
        directory = self.subtest("image")
        context = directory / "context"
        staged = self.stage(context, vendor=self.vendor())
        self.assertEqual(staged.returncode, 0, staged.stdout + staged.stderr)
        for image, expected in ((None, "Supply the pinned replacement image"),
                                ("", "Supply the pinned replacement image"),
                                ("books:latest", "Unpinned replacement image"),
                                ("books", "Unpinned replacement image"),
                                ("registry.invalid/books:1.0", "Unpinned replacement image")):
            with self.subTest(image=image):
                arguments = [sys.executable, str(STAGE), "commands", "--context", str(context)]
                if image is not None:
                    arguments += ["--image", image]
                refused = run(arguments)
                self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                self.assertIn(expected, refused.stderr)

    def plan(self, engine):
        context = self.subtest("commands-" + engine) / "context"
        self.assertEqual(self.stage(context, vendor=self.vendor()).returncode, 0)
        result = run([sys.executable, str(STAGE), "commands", "--context", str(context),
                      "--image", IMAGE_PINNED, "--prior", PRIOR_PINNED, "--engine", engine])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def commands_refused(self, **overrides):
        """`commands` with a deliberately wrong image or prior reference."""
        context = self.subtest("commands-refusal") / "context"
        self.assertEqual(self.stage(context, vendor=self.vendor()).returncode, 0)
        arguments = [sys.executable, str(STAGE), "commands", "--context", str(context),
                     "--image", overrides.get("image", IMAGE_PINNED),
                     "--engine", overrides.get("engine", "podman")]
        if overrides.get("prior") is not None:
            arguments += ["--prior", overrides["prior"]]
        return run(arguments)

    def steps(self, plan, flow=None):
        """Executable steps only. A line starting with '#' explains the flow; it is never run."""
        lines = ([plan["base_precheck"], plan["volume_precheck"], plan["image_source"]["build"],
                  plan["image_source"]["load"]] if flow is None else list(plan[flow]))
        if flow is None:
            lines += [*plan["fresh_install"], *plan["replacement"], *plan["rollback"]]
        return [line for line in lines if not line.startswith("#")]

    def test_the_replacement_commands_are_offline_pinned_and_credential_free(self):
        for engine in ("podman", "docker"):
            with self.subTest(engine=engine):
                plan = self.plan(engine)
                # Scan the executable command strings only, not the explanatory prose.
                blob = "\n".join([plan["base_precheck"], plan["image_source"]["build"],
                                  plan["image_source"]["load"], *plan["fresh_install"],
                                  *plan["replacement"], *plan["rollback"]])
                if engine == "podman":
                    self.assertIn("--pull=never", blob)  # build and run never pull
                else:
                    self.assertIn("--pull=false", blob)  # docker build: --pull never is invalid
                    self.assertNotIn("--pull never", blob)
                self.assertIn("--network=none", blob)  # neither engine may reach a registry
                self.assertIn("--build-arg BOOKS_BASE_IMAGE=" + BASE_PINNED, blob)
                self.assertIn(IMAGE_PINNED, blob)
                self.assertIn(PRIOR_PINNED, blob)  # a separate prior pinned reference
                self.assertIn("books-state:/var/lib/books", blob)
                self.assertIn("books-init:/var/lib/books-init", blob)
                self.assertIn("/etc/books:ro", blob)
                self.assertIn("migrate-job", blob)
                self.assertIn("return-service", blob)
                self.assertIn("--cap-drop=ALL", blob)
                self.assertIn("--read-only", blob)
                for forbidden in ("--privileged", "docker.sock", "podman.sock", "login", "--password"):
                    self.assertNotIn(forbidden, blob)


    def test_the_build_prechecks_the_pinned_base_and_stays_offline(self):
        for engine in ("podman", "docker"):
            with self.subTest(engine=engine):
                plan = self.plan(engine)
                self.assertIn("image inspect", plan["base_precheck"])
                self.assertIn(BASE_PINNED, plan["base_precheck"])
                self.assertIn("offline host", plan["offline_note"])
                self.assertIn("no guarantee", plan["offline_note"].lower())

    def test_the_offline_note_credits_the_pull_flag_not_network_none(self):
        """--network=none limits the build steps only: it is not claimed to prevent a base fetch."""
        for engine in ("podman", "docker"):
            with self.subTest(engine=engine):
                note = self.plan(engine)["offline_note"]
                self.assertIn("--pull", note)
                self.assertIn("--network=none", note)
                self.assertIn("not what prevents", note)
                self.assertIn("no guarantee", note.lower())

    # --- two pinned images: the prior release handles the old book -------------------------

    def test_the_replacement_requires_a_pinned_prior_image_distinct_from_the_candidate(self):
        for overrides, expected in (({"prior": None}, "Supply the pinned prior image"),
                                    ({"prior": ""}, "Supply the pinned prior image"),
                                    ({"prior": "books:latest"}, "Unpinned prior image"),
                                    ({"prior": "books:9.9"}, "Unpinned prior image"),
                                    ({"prior": IMAGE_PINNED}, "same pinned reference")):
            with self.subTest(overrides=overrides):
                refused = self.commands_refused(**overrides)
                self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                self.assertIn("prior image", refused.stderr)
                self.assertIn(expected, refused.stderr)
                self.assertEqual(refused.stdout.strip(), "", "a plan printed for a bad image pair")

    def test_the_old_book_is_frozen_backed_up_and_verified_under_the_prior_image(self):
        """The candidate image never touches the book it has not been validated against."""
        for engine in ("podman", "docker"):
            with self.subTest(engine=engine):
                plan = self.plan(engine)
                for action in (" freeze ", " backup ", " verify-backup "):
                    steps = [step for step in self.steps(plan, "replacement") if action in step]
                    self.assertTrue(steps, action)
                    for step in steps:
                        self.assertIn(PRIOR_PINNED, step)
                        self.assertNotIn(IMAGE_PINNED, step)

    def test_only_the_candidate_preflights_converts_and_returns_the_book_to_service(self):
        for engine in ("podman", "docker"):
            with self.subTest(engine=engine):
                plan = self.plan(engine)
                for action in (" preflight", " migrate-job", " return-service"):
                    steps = [step for step in self.steps(plan, "replacement") if action in step]
                    self.assertTrue(steps, action)
                    for step in steps:
                        self.assertIn(IMAGE_PINNED, step)
                        self.assertNotIn(PRIOR_PINNED, step)

    def test_conversion_requires_an_explicit_plan_then_the_recorded_approval(self):
        """migrate-job plans and stops; only the second run, carrying the reported digest, converts,
        and the book is not returned to service before that approval is applied."""
        plan = self.plan("podman")
        steps = self.steps(plan, "replacement")
        planned = [i for i, step in enumerate(steps)
                   if " migrate-job " in step and "<approval" not in step]
        approved = [i for i, step in enumerate(steps)
                    if " migrate-job " in step and "<approval" in step]
        returned = [i for i, step in enumerate(steps) if " return-service" in step]
        self.assertEqual(len(planned), 1, steps)
        self.assertEqual(len(approved), 1, steps)
        self.assertEqual(len(returned), 1, steps)
        self.assertTrue(steps[planned[0]].endswith("/var/lib/books-recovery/copy"),
                        "the planning run must carry no approval placeholder")
        self.assertLess(planned[0], approved[0], "the conversion ran before the plan")
        self.assertLess(approved[0], returned[0], "return-service ran before approval")

    def test_the_migration_plan_skips_approval_when_no_conversion_is_required(self):
        """A compatible book is returned to service without an approval: the plan's own instruction
        must skip the approved conversion when it reports `conversion: not required`, and use the
        digest only for the approval the plan actually requested."""
        plan = self.plan("podman")
        guidance = "\n".join(line for line in plan["replacement"] if line.startswith("#"))
        self.assertIn("conversion: not required", guidance)
        self.assertIn("skip the approved conversion step", guidance)
        self.assertIn("go straight from the plan to return-service", guidance)
        self.assertIn("conversion: awaiting approval", guidance)
        self.assertIn("only when the plan reports 'conversion: awaiting approval'", guidance)
        self.assertIn("authorizes nothing", guidance)  # a carried-over digest authorizes nothing
        steps = self.steps(plan, "replacement")
        approved = [step for step in steps if "<approval digest reported by the plan>" in step]
        self.assertEqual(len(approved), 1, steps)
        self.assertTrue(approved[0].endswith("<approval digest reported by the plan>"),
                        "the digest placeholder must be the argument, not part of another command")

    def test_the_migration_plan_stops_the_flow_when_the_plan_errors(self):
        """A plan that refuses is not an invitation to guess a digest or return the book anyway."""
        plan = self.plan("podman")
        guidance = "\n".join(line for line in plan["replacement"] if line.startswith("#"))
        self.assertIn("If the plan stops with an error, stop here", guidance)
        self.assertIn("nothing was converted", guidance)
        self.assertIn("the book stays held", guidance)
        self.assertIn("the rollback drill is the next step", guidance)
        steps = self.steps(plan, "replacement")
        planned = next(i for i, step in enumerate(steps) if " migrate-job " in step)
        self.assertFalse([step for step in steps[:planned] if " migrate-job " in step or " return-service" in step],
                         steps[:planned])
        returned = next(i for i, step in enumerate(steps) if " return-service" in step)
        self.assertLess(planned, returned, "the flow returns the book before the plan is read")

    # --- pull flags, per command ------------------------------------------------------------

    def test_every_run_never_pulls_on_both_engines(self):
        for engine in ("podman", "docker"):
            with self.subTest(engine=engine):
                plan = self.plan(engine)
                runs = [step for step in self.steps(plan) if step.startswith(engine + " run ")]
                self.assertGreaterEqual(len(runs), 5, plan)
                for step in runs:
                    self.assertIn("--pull=never", step)
                    self.assertIn("--rm", step)

    def test_the_build_pull_flag_stays_engine_specific(self):
        for engine, expected in (("podman", "--pull=never"), ("docker", "--pull=false")):
            with self.subTest(engine=engine):
                build = self.plan(engine)["image_source"]["build"]
                self.assertIn(expected, build)
                self.assertIn("--network=none", build)
                self.assertNotIn("--pull=false" if engine == "podman" else "--pull=never", build)
                self.assertNotIn("--pull never", build)

    # --- volumes, containers and bind mounts -------------------------------------------------

    def test_replacement_inspects_the_existing_volumes_before_touching_the_book(self):
        for engine in ("podman", "docker"):
            with self.subTest(engine=engine):
                plan = self.plan(engine)
                self.assertIn("volume inspect", plan["volume_precheck"])
                self.assertIn("books-state", plan["volume_precheck"])
                self.assertIn("books-init", plan["volume_precheck"])
                replacement = self.steps(plan, "replacement")
                self.assertEqual(replacement[0], plan["volume_precheck"])
                self.assertLess(replacement.index(plan["volume_precheck"]),
                                next(i for i, step in enumerate(replacement) if " freeze " in step))
                self.assertIn(plan["volume_precheck"], self.steps(plan, "fresh_install"))

    def test_the_stopped_serving_container_is_not_removed_twice(self):
        """The serving run is --rm: stopping it already removes it, so no separate rm step runs and
        no later flow stops it again. A rollback stages only after the service is confirmed stopped."""
        for engine in ("podman", "docker"):
            with self.subTest(engine=engine):
                plan = self.plan(engine)
                steps = self.steps(plan)
                self.assertFalse([step for step in steps if " rm " in step], steps)
                stopped = [step for step in steps if step == engine + " stop books"]
                self.assertEqual(len(stopped), 1, "stop the --rm serving container once, in the replacement flow")
                self.assertIn(engine + " stop books", self.steps(plan, "replacement"))
                rollback = self.steps(plan, "rollback")
                self.assertNotIn(engine + " stop books", rollback,
                                 "the rollback stopped an already stopped --rm container")
                confirmed = [i for i, step in enumerate(rollback) if step.startswith(engine + " ps -a")]
                self.assertEqual(len(confirmed), 1, rollback)
                staged = next(i for i, step in enumerate(rollback) if " restore " in step)
                self.assertLess(confirmed[0], staged, "the rollback staged before confirming the service stopped")
                self.assertIn("it is not stopped a second time", "\n".join(plan["rollback"]))
                self.assertIn("the service must still be stopped BEFORE staging", "\n".join(plan["rollback"]))
                serving = [step for step in steps if "--name books " in step]
                self.assertTrue(serving)
                for step in serving:
                    self.assertIn("--rm", step)

    def test_bind_mounts_are_quoted_and_required(self):
        for engine in ("podman", "docker"):
            with self.subTest(engine=engine):
                blob = "\n".join(self.steps(self.plan(engine)))
                for name in ("BOOKS_PROFILE_DIR", "BOOKS_RECOVERY_DIR", "BOOKS_ROLLBACK_PARENT"):
                    self.assertIn('"${' + name + ':?', blob)
                    self.assertNotIn("$" + name, blob)  # never an unquoted, unsettable expansion

    def test_rollback_stages_with_the_candidate_and_reopens_under_the_prior_release(self):
        """Only the matching prior release's own launcher may serve the restored copy."""
        for engine in ("podman", "docker"):
            with self.subTest(engine=engine):
                plan = self.plan(engine)
                steps = self.steps(plan, "rollback")
                staged = [i for i, step in enumerate(steps) if " restore " in step]
                reopened = [i for i, step in enumerate(steps) if " return-restored " in step]
                self.assertEqual(len(staged), 1, steps)
                self.assertEqual(len(reopened), 1, steps)
                self.assertIn(IMAGE_PINNED, steps[staged[0]])
                self.assertNotIn(PRIOR_PINNED, steps[staged[0]])
                self.assertIn(PRIOR_PINNED, steps[reopened[0]])
                self.assertNotIn(IMAGE_PINNED, steps[reopened[0]])
                self.assertLess(staged[0], reopened[0])
                serving = [step for step in steps if step.startswith(engine + " run ")]
                self.assertTrue(serving)
                self.assertIn(PRIOR_PINNED, serving[-1])
                self.assertIn("--pull=never", serving[-1])
                self.assertNotIn(IMAGE_PINNED, serving[-1])

    def test_build_and_load_are_alternatives_not_a_build_then_load_chain(self):
        plan = self.plan("podman")
        self.assertIn("build", plan["image_source"])
        self.assertIn("load", plan["image_source"])
        # The upgrade flow references the candidate source but never chains build then load, and
        # never loads a tar the operator does not have.
        replacement = "\n".join(plan["replacement"])
        self.assertNotIn("load -i", replacement)
        self.assertNotIn("build --pull", replacement)

    def test_fresh_initialization_is_separate_and_the_upgrade_never_initializes(self):
        plan = self.plan("podman")
        fresh = "\n".join(plan["fresh_install"])
        self.assertIn(" init", fresh)  # init exists only in the fresh-install flow
        self.assertIn(" start", fresh)
        replacement = "\n".join(plan["replacement"])
        self.assertNotIn(" init", replacement)
        self.assertNotIn(" new", replacement)
        self.assertIn(" freeze", replacement)
        self.assertIn(" backup ", replacement)

    def test_the_serving_container_cannot_write_the_backup_mount(self):
        plan = self.plan("podman")
        serving = [step for step in plan["fresh_install"] if " start" in step]
        self.assertTrue(serving)
        self.assertIn("/var/lib/books-recovery:ro", serving[0])  # read-only for the serving run
        backup = [step for step in plan["replacement"] if " backup " in step]
        self.assertTrue(backup)
        self.assertIn("/var/lib/books-recovery", backup[0])
        self.assertNotIn("/var/lib/books-recovery:ro", backup[0])  # operator runs mount it writable


    # --- the local approved vendor gate --------------------------------------------------

    def test_staging_refuses_a_missing_local_vendor_source(self):
        missing = self.subtest("missing") / "no-such-payload.tar.gz"
        result = self.stage(self.subtest("missing-stage"), payload=missing)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Nothing is downloaded", result.stderr)

    def test_staging_refuses_a_vendor_that_is_not_the_pinned_approved_set(self):
        vendor = self.vendor("not-approved")
        removed = next(line for line in REQUIREMENTS if line.split("==")[0].lower() == "django")
        name, version = removed.split("==")  # the exact pinned name, so this works on either OS
        shutil.rmtree(vendor / (name + "-" + version + ".dist-info"))
        extra = vendor / "somewhere-9.9.9.dist-info"
        extra.mkdir(mode=0o700)
        (extra / "METADATA").write_text("Metadata-Version: 2.1\nName: somewhere\nVersion: 9.9.9\n",
                                        encoding="utf-8")
        result = self.stage(self.subtest("not-approved-stage"), vendor=vendor)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("not the approved pinned set", result.stderr)

    def test_staging_refuses_a_payload_whose_pinned_requirements_differ(self):
        payload = synthetic_payload(self.subtest("stale-req") / "payload.tar.gz", {
            "opt/books/vendor/django/__init__.py": "",
            "opt/books/requirements-linux-amd64.txt": "Django==4.2.0\n",
            "opt/books/requirements-linux-amd64.lock": "Django==4.2.0\n",
        })
        result = self.stage(self.subtest("stale-req-stage"), payload=payload)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("different pinned set", result.stderr)

    def test_staging_refuses_unsafe_vendor_members(self):
        for name in ("opt/books/vendor/escape.py", "opt/books/vendor/link.py"):
            with self.subTest(name=name):
                members = {"opt/books/vendor/keep/__init__.py": ""}
                if name.endswith("escape.py"):
                    members[name] = ""
                    members["opt/books/vendor/../../outside.py"] = ""
                else:
                    members[name] = ("/etc/passwd",)
                payload = synthetic_payload(self.subtest("unsafe") / "payload.tar.gz", members)
                result = self.stage(self.subtest("unsafe-stage"), payload=payload)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("unsafe vendor member", result.stderr)

    # --- the staged application is this source tree, never a payload copy -----------------

    def test_provenance_distinguishes_current_and_stale_application_files(self):
        from deploy.container.stage import payload_provenance

        name = "opt/books/server.py"
        payload = synthetic_payload(self.subtest("provenance") / "payload.tar.gz",
                                    {name: "current", "opt/books/vendor/example.py": "vendor"})
        for content, expected in ((b"current", 0), (b"older", 1)):
            with self.subTest(content=content):
                report = payload_provenance(payload, {name: hashlib.sha256(content).hexdigest()})
                self.assertEqual(report["app_members"], 1)
                self.assertEqual(report["app_members_differing_from_this_source"], expected)

    def test_staging_carries_this_source_tree_and_reports_payload_differences(self):
        if not PAYLOAD.is_file():
            self.skipTest("no local vendor payload on this host: " + str(PAYLOAD))
        context = self.subtest("payload") / "context"
        staged = self.stage(context, payload=PAYLOAD)
        self.assertEqual(staged.returncode, 0, staged.stdout + staged.stderr)
        record = self.record(context)
        self.assertEqual(record["platform_claim"], "none")
        self.assertEqual(record["release"]["release"], MANIFEST["release"])
        self.assertEqual(record["release"]["migration_head"], MANIFEST["migration_head"])
        with tarfile.open(PAYLOAD) as archive:
            differences = sum(
                record["files"].get(member.name) != hashlib.sha256(archive.extractfile(member).read()).hexdigest()
                for member in archive if member.isfile() and member.name.startswith(APP_ROOT)
                and not member.name.startswith(APP_ROOT + "vendor/")
            )
        self.assertEqual(record["payload"]["app_members_differing_from_this_source"], differences)
        self.assertEqual(record["payload"]["payload_sha256"],
                         hashlib.sha256(PAYLOAD.read_bytes()).hexdigest())
        # The application in the context is the current source, not the payload's copy.
        for name in ("opt/books/server.py", "opt/books/installation.py", "opt/books/release.json"):
            self.assertEqual(record["files"][name],
                             hashlib.sha256((NATIVE / Path(name).name).read_bytes()).hexdigest(), name)
        self.assertFalse((context / "opt/books/manage.py").exists())
        self.assertEqual(run([sys.executable, str(STAGE), "verify", "--context", str(context),
                              "--payload", str(PAYLOAD)]).returncode, 0)

    def test_the_launcher_lists_do_not_drift(self):
        """The staged context and the packaged layout carry the same native launcher as the
        native payload (M12_TICKETS.md 006: "Verified native behavior -> separate Podman/Docker
        reference package"). Fails if deploy/native/build.py LAUNCHER grows and either copy is
        left behind."""
        self.assertEqual(PACKAGED_MODULES, build.LAUNCHER,
                         "the packaged launcher copy drifted from deploy/native/build.py LAUNCHER")
        context = self.subtest("launcher-drift") / "context"
        staged = self.stage(context, vendor=self.vendor("launcher-drift"))
        self.assertEqual(staged.returncode, 0, staged.stdout + staged.stderr)
        root_files = sorted(name[len(APP_ROOT):] for name in self.record(context)["files"]
                            if name.startswith(APP_ROOT) and "/" not in name[len(APP_ROOT):])
        self.assertEqual(root_files, sorted(build.LAUNCHER + OPERATOR_FILES + ("LICENSE",)),
                         "deploy/container/stage.py APP_MODULES drifted from the native launcher")

    def test_staging_is_reproducible_and_verifiable_from_its_own_bytes(self):
        vendor = self.vendor("reproducible")
        first, second = self.subtest("repro-1") / "context", self.subtest("repro-2") / "context"
        for context in (first, second):
            result = self.stage(context, vendor=vendor)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((first / "staged.json").read_bytes(), (second / "staged.json").read_bytes())
        self.assertEqual(run([sys.executable, str(STAGE), "verify", "--context", str(first)]).returncode, 0)

    def test_verify_refuses_a_tampered_or_padded_context(self):
        context = self.subtest("tamper") / "context"
        self.assertEqual(self.stage(context, vendor=self.vendor("tamper-vendor")).returncode, 0)
        target = context / "opt/books/server.py"
        target.write_bytes(target.read_bytes() + b"# changed\n")
        refused = run([sys.executable, str(STAGE), "verify", "--context", str(context)])
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("does not match its record", refused.stderr)

        context = self.subtest("padded") / "context"
        self.assertEqual(self.stage(context, vendor=self.vendor("padded-vendor")).returncode, 0)
        (context / "extra.txt").write_text("not part of the reference", encoding="utf-8")
        refused = run([sys.executable, str(STAGE), "verify", "--context", str(context)])
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("Unmanaged file", refused.stderr)

    def test_the_reference_package_keeps_credentials_and_the_engine_outside_the_app(self):
        containerfile = CONTAINERFILE.read_text(encoding="utf-8")
        compose = COMPOSE.read_text(encoding="utf-8")
        reference = REFERENCE.read_text(encoding="utf-8")
        # The base ARG is declared once for FROM and redeclared after FROM so the guard RUN can
        # read it; neither declaration carries a default value to fall back on.
        self.assertEqual(containerfile.count("ARG BOOKS_BASE_IMAGE"), 2)
        self.assertNotIn("ARG BOOKS_BASE_IMAGE=", containerfile)
        self.assertIn("FROM ${BOOKS_BASE_IMAGE}", containerfile)
        self.assertTrue(containerfile.index("ARG BOOKS_BASE_IMAGE",
                                            containerfile.index("FROM ${BOOKS_BASE_IMAGE}")) > 0)
        self.assertIn("USER 10001:10001", containerfile)
        # No VOLUME instruction: the engine must not auto-create an anonymous volume for a mount
        # the operator forgot (an anonymous books-init volume would re-arm initialization). The
        # word may appear in the explanatory comments; what must be absent is the instruction.
        self.assertFalse(any(line.strip().startswith("VOLUME") for line in containerfile.splitlines()))

        self.assertIn("/opt/books/server.py", containerfile)
        self.assertIn('CMD ["preflight"]', containerfile)
        for forbidden in ("--privileged", "docker.sock", "podman.sock", ":latest", "docker login"):
            self.assertNotIn(forbidden, containerfile)
        self.assertIn("${BOOKS_IMAGE_REF:?", compose)
        self.assertIn("pull_policy: never", compose)  # Compose must not pull a pinned image
        self.assertIn("cap_drop", compose)
        self.assertIn("no-new-privileges", compose)
        self.assertNotIn("privileged: true", compose)
        self.assertNotIn(":latest", compose)
        # Fixed named volumes matching the CLI, declared external so Compose never creates an
        # empty volume for a replacement, and the recovery bind read-only on the serving service.
        self.assertIn("name: books-state", compose)
        self.assertIn("name: books-init", compose)
        self.assertEqual(compose.count("external: true"), 2)
        self.assertIn("/var/lib/books-recovery:ro", compose)
        for engine in ("podman", "docker"):
            self.assertIn(engine, reference)
        # Private umask staging used to leave the root-owned launcher unreadable.
        self.assertIn("chmod -R a+rX,a-w /opt/books", containerfile)
        self.assertIn("chmod 700 /var/lib/books /var/lib/books-init", containerfile)
        self.assertIn("not verified", reference.lower())
        # The reference explains the container-local loopback and the read-only recovery mount.
        self.assertIn("127.0.0.1", reference)
        self.assertIn("loopback", reference.lower())
        self.assertIn("Read-only for the serving container", reference)



class ContainerEntrypointTests(unittest.TestCase):
    """The real launcher, run the way the reference image runs it, against the three mounts.

    The mounts are ordinary directories in the test's own temporary tree: the book volume, the
    installation-record volume kept outside book storage, and the operator profile bind. This is
    the entrypoint and its storage contract, not an engine claim.
    """

    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory(prefix="books-m12-006-class-")
        cls.root = Path(cls.scratch.name)
        cls.book = cls.build_book("a")

    @classmethod
    def tearDownClass(cls):
        cls.scratch.cleanup()

    @classmethod
    def migrate(cls, data_dir):
        """Real Django migrations into an isolated synthetic data directory."""
        environment = dict(os.environ, PYTHONPATH=str(ROOT), DJANGO_DEBUG="1",
                           DJANGO_SETTINGS_MODULE="config.settings", DJANGO_DATA_DIR=str(data_dir))
        environment.pop("DJANGO_TEST_DB", None)
        environment.pop("DJANGO_SECRET_KEY", None)
        result = run([sys.executable, "manage.py", "migrate", "--no-input", "--verbosity", "0"],
                     cwd=ROOT, env=environment)
        assert result.returncode == 0, result.stdout + result.stderr

    @classmethod
    def build_book(cls, name):
        """Explicit initialization exactly as the launcher performs it."""
        state = cls.root / "seed" / name / "books"
        ledger = cls.root / "seed" / name / "books-init" / "installation.json"
        profile = synthetic_profile(release=MANIFEST["release"])
        key = installation.prepare_new(state, profile, MANIFEST, ledger)
        cls.migrate(state)
        installation.finalize_new(state, profile, MANIFEST, ledger, installation.identity_of(key))
        return {"state": state, "ledger": ledger, "profile": profile,
                "identity": installation.identity_of(key)}

    def subtest(self, name):
        holder = tempfile.TemporaryDirectory(prefix="books-m12-006-entry-")
        self.addCleanup(holder.cleanup)
        return Path(holder.name)

    def mounts(self, name, book=None, state="mounted", profile=None):
        """A container-shaped installation: three separate mount points, nothing shared."""
        directory = self.subtest(name)
        (directory / "mnt" / "books-init").mkdir(mode=0o700, parents=True)
        (directory / "etc" / "books").mkdir(mode=0o700, parents=True)
        book = book or self.book
        profile_path = directory / "etc" / "books" / "installation.json"
        profile_path.write_text(json.dumps(profile if profile is not None else book["profile"]),
                                encoding="utf-8")
        mounts = {"directory": directory, "state": directory / "mnt" / "books",
                  "ledger": directory / "mnt" / "books-init" / "installation.json",
                  "profile_path": profile_path, "identity": book["identity"]}
        if state == "mounted":
            shutil.copytree(book["state"], mounts["state"])
            shutil.copy2(book["ledger"], mounts["ledger"])
        elif state == "ledger-only":  # the book volume is gone; the installer record remains
            shutil.copy2(book["ledger"], mounts["ledger"])
        elif state == "state-only":  # only the book volume was mounted
            shutil.copytree(book["state"], mounts["state"])
        elif state in ("empty", "blank-installer"):
            mounts["state"].mkdir(mode=0o700)
        return mounts

    def launcher(self, mounts, *arguments):
        environment = dict(os.environ, PYTHONPATH=str(ROOT), BOOKS_STATE_DIR=str(mounts["state"]),
                           BOOKS_PROFILE=str(mounts["profile_path"]),
                           BOOKS_INSTALL_RECORD=str(mounts["ledger"]))
        for name in ("DJANGO_TEST_DB", "DJANGO_SECRET_KEY", "DJANGO_DATA_DIR", "DJANGO_DEBUG",
                     "DJANGO_SETTINGS_MODULE"):
            environment.pop(name, None)
        return run([sys.executable, str(SERVER), *arguments], cwd=ROOT, env=environment)

    def packaged(self, mounts, root, *arguments):
        """Run the packaged launcher the way the image entrypoint runs it."""
        environment = dict(os.environ, BOOKS_STATE_DIR=str(mounts["state"]),
                           BOOKS_PROFILE=str(mounts["profile_path"]),
                           BOOKS_INSTALL_RECORD=str(mounts["ledger"]))
        for name in ("DJANGO_TEST_DB", "DJANGO_SECRET_KEY", "DJANGO_DATA_DIR", "DJANGO_DEBUG",
                     "DJANGO_SETTINGS_MODULE", "PYTHONPATH", "PYTHONHOME"):
            environment.pop(name, None)
        return run([sys.executable, "-I", "-B", "-S", str(root / "server.py"), *arguments],
                   cwd=str(root), env=environment)

    def snapshot(self, mounts):
        """Every book and installation file, excluding the transient SQLite sidecars and the
        OS file locks, which are not book records (installation.COMPANION_FILES,
        maintenance.LOCK_FILES)."""
        skip = installation.COMPANION_FILES | maintenance.LOCK_FILES
        return {str(path.relative_to(mounts["directory"])) + "=" + hashlib.sha256(
            path.read_bytes()).hexdigest() for path in sorted(mounts["directory"].rglob("*"))
            if path.is_file() and path.name not in skip}

    def report(self, result):
        return json.loads(result.stderr or result.stdout)

    # --- replacement refuses absent, empty, incomplete and wrong storage -------------------

    def test_a_missing_state_volume_stops_before_any_initialization(self):
        """The book volume was never mounted (or was wiped) while the installation record and
        the operator profile are still there: the launcher refuses and creates nothing."""
        mounts = self.mounts("missing-volume", state="ledger-only")
        preflight = self.launcher(mounts, "preflight")
        self.assertEqual(preflight.returncode, 1, preflight.stdout + preflight.stderr)
        facts = self.report(preflight)
        self.assertEqual(facts["storage"], "missing")
        self.assertEqual(facts["ledger"], "consumed")
        self.assertFalse(facts["may_start"])
        self.assertFalse(facts["may_initialize"])
        self.assertIn("Check the mount", facts["guidance"])
        self.assertIn("Restore the book", " ".join(facts["reasons"]))
        for command in ("start", "init", "new"):
            with self.subTest(command=command):
                refused = self.launcher(mounts, command)
                self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertFalse(mounts["state"].exists(), "startup created book storage")
        self.assertEqual(mounts["ledger"].read_bytes(), self.book["ledger"].read_bytes(),
                         "a missing mount re-armed the consumed installer record")

    def test_a_book_without_its_installation_record_mount_is_incomplete(self):
        """Only the book volume was mounted: the anchored book is not fully identified, and the
        launcher refuses instead of re-arming a new installer record."""
        mounts = self.mounts("missing-record", state="state-only")
        refused = self.launcher(mounts, "start")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        facts = self.report(refused)
        self.assertEqual(facts["storage"], "book")
        self.assertEqual(facts["ledger"], "missing")
        self.assertIn("installation record is missing", " ".join(facts["reasons"]))
        self.assertFalse(mounts["ledger"].exists(), "the launcher created an installation record")

    def test_an_empty_volume_refuses_service_and_only_explicit_initialization_creates_a_book(self):
        service = self.mounts("empty-service", state="empty", profile=legacy_profile())
        started = self.launcher(service, "start")
        self.assertEqual(started.returncode, 1, started.stdout + started.stderr)
        self.assertEqual(self.report(started)["storage"], "blank")
        unarmed = self.launcher(service, "init")
        self.assertEqual(unarmed.returncode, 1, unarmed.stdout + unarmed.stderr)
        self.assertFalse((service["state"] / "db.sqlite3").exists(),
                         "a service profile without an installer authorization created a book")

        installer = self.mounts("blank-installer", state="blank-installer",
                                profile=synthetic_profile(release=MANIFEST["release"]))
        initialized = self.launcher(installer, "init")
        self.assertEqual(initialized.returncode, 0, initialized.stdout + initialized.stderr)
        self.assertEqual(json.loads(initialized.stdout)["initialized"],
                         installation.identity_of((installer["state"] / ".signing-key").read_text()))
        self.assertTrue(installer["ledger"].is_file(), "the installation record is not in its own mount")
        self.assertFalse(installer["ledger"].is_relative_to(installer["state"]),
                         "the installation record lives inside book storage")
        facts = self.report(self.launcher(installer, "preflight"))
        self.assertEqual(facts["storage"], "book")
        self.assertTrue(facts["may_start"])

    def test_a_wiped_volume_does_not_rearm_the_consumed_installer(self):
        installer = self.mounts("wiped", state="blank-installer",
                                profile=synthetic_profile(release=MANIFEST["release"]))
        initialized = self.launcher(installer, "init")
        self.assertEqual(initialized.returncode, 0, initialized.stdout + initialized.stderr)
        identity = json.loads(initialized.stdout)["initialized"]
        record_before = installer["ledger"].read_bytes()
        for entry in list(installer["state"].iterdir()):  # the volume is gone or was never mounted
            entry.unlink()
        again = self.launcher(installer, "init")
        self.assertEqual(again.returncode, 1, again.stdout + again.stderr)
        facts = self.report(again)
        self.assertEqual(facts["ledger"], "consumed")
        self.assertIn("Restore the book", " ".join(facts["reasons"]))
        self.assertFalse((installer["state"] / "db.sqlite3").exists(),
                         "a missing mount was treated as an invitation to create another owner")
        self.assertEqual(installer["ledger"].read_bytes(), record_before)
        self.assertEqual(json.loads(record_before)["book_identity"], identity)
        self.assertEqual(self.launcher(installer, "start").returncode, 1)

    def test_an_incomplete_volume_is_refused(self):
        mounts = self.mounts("incomplete")
        (mounts["state"] / "db.sqlite3").unlink()
        result = self.launcher(mounts, "start")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        facts = self.report(result)
        self.assertEqual(facts["storage"], "incomplete")
        self.assertIn("missing db.sqlite3", " ".join(facts["reasons"]))

    def test_a_wrong_volume_is_refused_by_identity(self):
        swapped = self.mounts("swapped-database")
        foreign_key = secrets.token_urlsafe(64)
        (swapped["state"] / ".signing-key").write_text(foreign_key, encoding="ascii")
        os.chmod(swapped["state"] / ".signing-key", 0o600)
        (swapped["state"] / ".initialized").write_text(installation.identity_of(foreign_key),
                                                       encoding="ascii")
        os.chmod(swapped["state"] / ".initialized", 0o600)
        result = self.launcher(swapped, "start")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        reasons = " ".join(self.report(result)["reasons"])
        self.assertIn("belongs to a different installation", reasons)
        self.assertIn("does not match the recorded installation", reasons)

        foreign_installer = self.mounts("foreign-installer",
                                        profile=synthetic_profile(
                                            installation_id=hashlib.sha256(b"other").hexdigest()[:32]))
        result = self.launcher(foreign_installer, "preflight")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        facts = self.report(result)
        self.assertEqual(facts["ledger"], "foreign")
        self.assertIn("belongs to a different installation", " ".join(facts["reasons"]))

    # --- exactly one writer ---------------------------------------------------------------

    def test_a_second_writer_is_refused_and_the_book_is_untouched(self):
        mounts = self.mounts("competing-writer")
        held = maintenance.writer_lock(source=mounts["state"])
        self.assertIsNotNone(held[0], held[1])
        try:
            before = self.snapshot(mounts)
            result = self.launcher(mounts, "start")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("Another Books instance is already serving this book",
                          " ".join(self.report(result)["reasons"]))
            self.assertEqual(self.snapshot(mounts), before, "the refused instance changed the book")
        finally:
            held[0].release()
        started = self.launcher(mounts, "preflight")
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)

    # --- the packaged image layout ---------------------------------------------------------

    def build_packaged_layout(self, packaged, vendor):
        """The layout the Containerfile copies into /opt/books: launcher modules at the
        application root, core/, config/, templates/, the bundled vendor beside them, and no
        manage.py. The same native code, not a container rewrite."""
        packaged = Path(packaged)
        packaged.mkdir(mode=0o700)
        for folder, suffixes in (("core", {".py"}), ("config", {".py"}),
                                 ("templates", {".html", ".js", ".css"})):
            for file in sorted((ROOT / folder).rglob("*")):
                if file.suffix not in suffixes or file.name.startswith("tests"):
                    continue
                target = packaged / file.relative_to(ROOT)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(file, target)
        for name in PACKAGED_MODULES:
            shutil.copy2(NATIVE / name, packaged / name)
        link = packaged / "vendor"
        link.mkdir(mode=0o700)
        for entry in Path(vendor).iterdir():
            os.symlink(str(entry), str(link / entry.name))
        return packaged

    def packaged_vendor(self):
        try:
            import django  # noqa: F401  (only to locate the bundled vendor in this guest)
        except ImportError:
            return None
        vendor = Path(os.environ.get("BOOKS_VENDOR_DIR") or Path(django.__file__).resolve().parents[1])
        return vendor if (vendor / "django").is_dir() else None

    @unittest.skipUnless(os.name == "posix", "the packaged layout needs the bundled Linux vendor")
    def test_the_packaged_entrypoint_recognizes_the_book_and_refuses_a_second_writer(self):
        vendor = self.packaged_vendor()
        if vendor is None:
            self.skipTest("no importable bundled vendor in this guest")
        directory = self.subtest("packaged")
        packaged = self.build_packaged_layout(directory / "opt-books", vendor)
        self.assertFalse((packaged / "manage.py").exists())
        mounts = self.mounts("packaged-mounts")
        probe = run([sys.executable, "-I", "-B", "-S", "-c",
                     "import sys; sys.path[:0] = sys.argv[1:]; import django; print(django.__file__)",
                     str(packaged), str(packaged / "vendor")])
        self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)
        self.assertTrue(Path(probe.stdout.strip()).is_relative_to(packaged / "vendor"),
                        "the packaged layout did not import Django from the bundled vendor")

        # The image entrypoint: the packaged launcher, the isolated interpreter flags, and
        # the three mounts.
        packaged_run = self.packaged(mounts, packaged, "preflight")
        self.assertEqual(packaged_run.returncode, 0, packaged_run.stdout + packaged_run.stderr)
        facts = json.loads(packaged_run.stdout)
        self.assertEqual(facts["storage"], "book")
        self.assertEqual(facts["identity"], mounts["identity"])
        self.assertTrue(facts["may_start"])

        held = maintenance.writer_lock(source=mounts["state"])
        self.assertIsNotNone(held[0], held[1])
        try:
            competing = self.packaged(mounts, packaged, "start")
            self.assertEqual(competing.returncode, 1, competing.stdout + competing.stderr)
            self.assertIn("Another Books instance is already serving this book",
                          " ".join(json.loads(competing.stderr)["reasons"]))
        finally:
            held[0].release()

    @unittest.skipUnless(os.name == "posix", "the packaged layout needs the bundled Linux vendor")
    def test_the_packaged_entrypoint_initializes_a_blank_volume_once(self):
        vendor = self.packaged_vendor()
        if vendor is None:
            self.skipTest("no importable bundled vendor in this guest")
        packaged = self.build_packaged_layout(self.subtest("packaged-init") / "opt-books", vendor)
        mounts = self.mounts("packaged-blank", state="empty",
                             profile=synthetic_profile(release=MANIFEST["release"]))
        refused = self.packaged(mounts, packaged, "start")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertEqual(json.loads(refused.stderr)["storage"], "blank")
        initialized = self.packaged(mounts, packaged, "init")
        self.assertEqual(initialized.returncode, 0, initialized.stdout + initialized.stderr)
        report = json.loads(initialized.stdout)
        self.assertEqual(report["migration_head"], MANIFEST["migration_head"])
        self.assertEqual(self.packaged(mounts, packaged, "preflight").returncode, 0)
        again = self.packaged(mounts, packaged, "new")
        self.assertEqual(again.returncode, 1, again.stdout + again.stderr)
        self.assertIn("already installed", again.stderr)


if __name__ == "__main__":
    unittest.main()
