"""Offline staging for the Books container reference (M12-006).

Standard library only, like the native launcher modules. It contacts nothing, downloads
nothing, runs no container engine and installs nothing: it assembles a reproducible build
context from this source tree plus the local approved Linux vendor, and refuses instead of
guessing. Contract: UPGRADE_ROADMAP.md §Owner experience ("Books never contacts a release
server ... No registry credentials or container engine socket inside Books") and
§Persistent installation, M12_TICKETS.md 006, M0_TECHNICAL_PLAN §Stack and deployment
("Pin package/image versions", "private documents ... outside the container writable layer")
and §Backup, restore, and update gate ("apply the update with pinned packages or images"),
M0_RETENTION §Product behavior, PERMISSIONS.md §Authority by operation.

Three rules this file enforces:

* the application in the image is always the application in THIS source tree. The vendor
  payload supplies only the pinned vendor set; its own application copies are compared and
  reported, never staged, so a stale payload can never smuggle a stale app into an image;
* the vendor must be the local approved pinned set: it has to hash-match the packaged
  requirements files and hash-match the pinned package list, or staging refuses;
* the base image reference must be pinned by the operator - a digest-pinned reference
  (`name@sha256:...`) or an immutable image ID (`sha256:...`). There is no default, no
  `:latest` and no mutable-tag fallback, and nothing here supplies a digest.

Usage:
  python deploy/container/stage.py stage --out <new context dir> \
      [--payload dist/native/Books-Ubuntu.payload | --vendor <approved vendor dir>] \
      --base <name@sha256:... | sha256:...>
  python deploy/container/stage.py verify --context <context dir> [--payload <payload>]
  python deploy/container/stage.py commands --context <context dir> \
      --image <candidate: name@sha256:... | sha256:...> \
      --prior <the pinned image now serving the book> [--engine podman|docker]

This produces a staging context and the operator command sequence. It is not a built image,
not a supported release pair and not a platform claim: no container engine is available on
the hosts used for this ticket (deploy/container/README.md §Engine availability).
"""
import argparse
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import sys
import tarfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
NATIVE = ROOT / "deploy" / "native"
DEFAULT_PAYLOAD = "dist/native/Books-Ubuntu.payload"
VENDOR_PREFIX = "opt/books/vendor/"
APP_PREFIX = "opt/books/"
CONTEXT_RECORD = "staged.json"
SCHEMA_VERSION = 1

# The packaged application layout, exactly as deploy/native/build.py installs it into
# /opt/books. Keeping one list here and there is deliberate: the container image and the
# native payload must carry the same application, and the launcher is the same code.
# APP_MODULES is deploy/native/build.py LAUNCHER plus the three operator files this staging
# needs; core/tests_m12_006.py fails if either list drifts from the other.
APP_FOLDERS = (("core", {".py"}), ("config", {".py"}), ("templates", {".html", ".js", ".css"}),
               ("docs/manuals", {".md"}))
APP_MODULES = ("server.py", "installation.py", "maintenance.py", "recovery.py", "migration_job.py",
               "return_service.py", "network_selection.py", "network_boot.py", "network_events.py",
               "service_boot.py", "issuer.py", "ca_recovery.py", "books_admin.py",
               "network_operator.py", "access_profile.py", "access_menu.py", "discovery.py",
               "tls_policy.py", "release.json",
               "requirements-linux-amd64.txt", "requirements-linux-amd64.lock", "DEPENDENCIES.md")
REQUIRED_MEMBERS = ("requirements-linux-amd64.txt", "requirements-linux-amd64.lock")

IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
DIGEST_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*@sha256:[0-9a-f]{64}")
UNSAFE = "unsafe vendor member: "


class StagingError(Exception):
    """Staging stopped instead of guessing."""


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def pinned_reference(value, label="image reference"):
    """The operator-supplied base or image reference, classified. Refuses anything mutable."""
    if value is None or not str(value).strip():
        raise StagingError("Supply the pinned " + label + " yourself: a digest-pinned reference "
                           "(name@sha256:...) or the immutable image ID (sha256:...) you verified "
                           "locally. There is no default and no mutable-tag fallback.")
    value = str(value).strip()
    if IMAGE_ID.fullmatch(value):
        return value, "immutable image ID"
    if DIGEST_REF.fullmatch(value):
        return value, "digest-pinned reference"
    raise StagingError("Unpinned " + label + ": " + value + ". Books does not follow a moving "
                       "tag and will not invent a digest: supply the exact "
                       "name@sha256:<64 hex> reference or the sha256:<64 hex> image ID.")


def read_requirements():
    lines = [line.strip() for line in (NATIVE / "requirements-linux-amd64.txt").read_text().splitlines()
             if line.strip()]
    if not lines or any(not re.fullmatch(r"[A-Za-z0-9_.-]+==[0-9][0-9A-Za-z.]*", line) for line in lines):
        raise StagingError("The pinned Linux requirement list is unusable")
    return lines


def check_approved_vendor(vendor):
    """The vendor must be exactly the pinned approved set (deploy/native/DEPENDENCIES.md)."""
    versions = {item.name + "==" + item.version for item in importlib.metadata.distributions(path=[str(vendor)])}
    if versions != set(read_requirements()):
        missing = sorted(set(read_requirements()) - versions)
        extra = sorted(versions - set(read_requirements()))
        raise StagingError("The local vendor is not the approved pinned set"
                           + (": missing " + ", ".join(missing) if missing else "")
                           + (": added " + ", ".join(extra) if extra else ""))
    return sorted(versions)


def stage_app(context):
    """Stage the application from THIS source tree. Never from a payload copy."""
    staged = {}
    for folder, suffixes in APP_FOLDERS:
        for source in sorted((ROOT / folder).rglob("*")):
            if source.suffix not in suffixes or source.name.startswith("tests"):
                continue
            if source.is_symlink() or not source.is_file():
                raise StagingError("Refusing a non-regular application file: " + str(source))
            relative = source.relative_to(ROOT)
            if not source.resolve().is_relative_to(ROOT):
                raise StagingError("Application file escapes the source tree: " + str(relative))
            target = context / APP_PREFIX / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            staged[APP_PREFIX + relative.as_posix()] = sha256(target.read_bytes())
    for name in APP_MODULES:
        source = NATIVE / name
        if not source.is_file():
            raise StagingError("Missing packaged launcher module: " + name)
        target = context / APP_PREFIX / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        staged[APP_PREFIX + name] = sha256(target.read_bytes())
    target = context / APP_PREFIX / "LICENSE"
    shutil.copyfile(ROOT / "LICENSE", target)
    staged[APP_PREFIX + "LICENSE"] = sha256(target.read_bytes())
    return staged


def extract_vendor(payload, context):
    """Only regular files under opt/books/vendor/ from the local payload, into the context."""
    count, aggregate = 0, []
    with tarfile.open(str(payload), "r:*") as tar:
        for member in tar:
            if not member.name.startswith(VENDOR_PREFIX):
                continue
            relative = member.name[len(VENDOR_PREFIX):]
            parts = Path(relative).parts
            if not relative or ".." in parts or relative.startswith(("/", "\\")):
                raise StagingError(UNSAFE + member.name)
            if member.isdir():
                continue
            if not member.isfile():
                raise StagingError(UNSAFE + member.name + " (not a regular file)")
            target = context / VENDOR_PREFIX.rstrip("/") / Path(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("wb") as out:
                shutil.copyfileobj(tar.extractfile(member), out)
            aggregate.append(target.relative_to(context).as_posix() + "\0" + sha256(target.read_bytes()))
            count += 1
    if count == 0:
        raise StagingError("The payload carries no vendor files: " + str(payload))
    return count, sha256("\n".join(sorted(aggregate)).encode("utf-8"))


def copy_vendor(vendor, context):
    """An already unpacked approved vendor directory, copied without links."""
    count, aggregate = 0, []
    for source in sorted(Path(vendor).rglob("*")):
        relative = source.relative_to(vendor)
        if source.is_symlink():
            raise StagingError(UNSAFE + str(source) + " (symlink)")
        if not source.is_file() or "__pycache__" in relative.parts or relative.parts[0] == "bin":
            continue
        target = context / VENDOR_PREFIX.rstrip("/") / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        aggregate.append(target.relative_to(context).as_posix() + "\0" + sha256(target.read_bytes()))
        count += 1
    if count == 0:
        raise StagingError("The vendor directory carries no files: " + str(vendor))
    return count, sha256("\n".join(sorted(aggregate)).encode("utf-8"))


def payload_provenance(payload, staged_app):
    """Report what the payload's own application copies say, without staging them."""
    members, diverged = 0, 0
    with tarfile.open(str(payload), "r:*") as tar:
        for member in tar:
            if not member.name.startswith(APP_PREFIX) or member.isdir():
                continue
            relative = member.name[len(APP_PREFIX):]
            if relative.startswith("vendor/") or ".." in Path(relative).parts:
                continue
            if not member.isfile():
                raise StagingError(UNSAFE + member.name + " (not a regular file)")
            members += 1
            digest = sha256(tar.extractfile(member).read())
            if relative in REQUIRED_MEMBERS and staged_app.get(APP_PREFIX + relative) != digest:
                raise StagingError("The payload's pinned requirement list does not match this "
                                   "source tree: the vendor belongs to a different pinned set.")
            if staged_app.get(APP_PREFIX + relative) != digest:
                diverged += 1
    return {"payload_sha256": file_digest(payload), "app_members": members,
            "app_members_differing_from_this_source": diverged}


def stage(context, base, payload=None, vendor=None):
    base_ref, base_form = pinned_reference(base, "base image")
    context = Path(context)
    if context.exists() and any(context.iterdir()):
        raise StagingError("The staging context must be new and empty: " + str(context))
    if bool(payload) == bool(vendor):
        raise StagingError("Supply exactly one local vendor source: --payload or --vendor")
    manifest = json.loads((NATIVE / "release.json").read_text(encoding="utf-8"))
    staged_app = stage_app(context)
    source = Path(payload) if payload else Path(vendor)
    if not source.exists():
        raise StagingError("The local vendor source is missing: " + str(source)
                           + ". Nothing is downloaded; build the native payload or supply the "
                             "approved vendor directory.")
    if payload:
        count, vendor_digest = extract_vendor(source, context)
        provenance = payload_provenance(source, staged_app)
    else:
        count, vendor_digest = copy_vendor(source, context)
        provenance = {"payload_sha256": "", "app_members": 0,
                      "app_members_differing_from_this_source": 0}
    packages = check_approved_vendor(context / VENDOR_PREFIX.rstrip("/"))
    record = {"kind": "books-container-staging", "schema_version": SCHEMA_VERSION,
              "platform_claim": "none",
              "base_image": {"reference": base_ref, "form": base_form},
              "release": {key: manifest[key] for key in
                          ("release", "status", "app_version", "migration_head", "supported_sources",
                           "platform_claim")},
              "vendor": {"source": str(source), "files": count, "packages": len(packages),
                         "aggregate_sha256": vendor_digest},
              "payload": provenance,
              "app": {"files": len(staged_app), "aggregate_sha256": sha256("\n".join(
                  name + "\0" + value for name, value in sorted(staged_app.items())).encode("utf-8"))},
              "files": staged_app}
    (context / CONTEXT_RECORD).write_text(json.dumps(record, indent=2, sort_keys=True) + "\n",
                                          encoding="utf-8")
    return record


def verify(context, payload=None):
    """Re-verify a staged context from its own bytes; nothing is re-staged."""
    context = Path(context)
    try:
        record = json.loads((context / CONTEXT_RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError) as problem:
        raise StagingError("The staging record cannot be read: " + str(problem))
    pinned_reference(record.get("base_image", {}).get("reference"), "staged base image")
    app, vendor = {}, []
    for path in sorted(context.rglob("*")):
        if path.is_symlink():
            raise StagingError("Refusing a symlink in the staging context: " + str(path))
        if not path.is_file() or path.name == CONTEXT_RECORD:
            continue
        relative = path.relative_to(context).as_posix()
        digest = sha256(path.read_bytes())
        if relative.startswith(VENDOR_PREFIX):
            vendor.append(relative + "\0" + digest)
        elif relative.startswith(APP_PREFIX):
            app[relative] = digest
        else:
            raise StagingError("Unmanaged file in the staging context: " + relative)
    if app != record["files"]:
        missing = sorted(set(record["files"]) - set(app))
        changed = sorted(name for name in set(app) & set(record["files"]) if app[name] != record["files"][name])
        raise StagingError("The staged application does not match its record"
                           + (": missing " + ", ".join(missing[:5]) if missing else "")
                           + (": changed " + ", ".join(changed[:5]) if changed else ""))
    if sha256("\n".join(sorted(vendor)).encode("utf-8")) != record["vendor"]["aggregate_sha256"]:
        raise StagingError("The staged vendor does not match its record")
    if len(vendor) != record["vendor"]["files"]:
        raise StagingError("The staged vendor file count does not match its record")
    check_approved_vendor(context / VENDOR_PREFIX.rstrip("/"))
    if payload:
        provenance = payload_provenance(Path(payload), app)
        if provenance["payload_sha256"] != record["payload"]["payload_sha256"]:
            raise StagingError("The vendor payload is not the one this context was staged from")
    return {"verified": True, "app_files": len(app), "vendor_files": len(vendor),
            "base_image": record["base_image"], "release": record["release"]["release"]}


def commands(context, image, prior, engine):
    """The pinned offline replacement sequence, for the operator to run themselves.
    Books performs none of it (DEC-UPGRADE-001).

    Two pinned images, never one. The PRIOR image is the release that is actually serving the
    book, so the freeze, the backup and the backup verification run under it: the old book is
    never handled by code it has not been validated against. The CANDIDATE image is the pinned
    replacement, and only it preflights the replacement, plans the migration, converts against the
    recorded approval and returns the book to service. A rollback stages the verified copy with
    the candidate and reopens the staged target under the prior release, because only the matching
    prior release's own launcher may serve that copy (deploy/native/return_service.py).

    Fresh initialization and replacement are separate flows: the upgrade flow never initializes.
    Building the candidate from the staged context and loading it from your own archive are
    alternatives, never a build-then-load-a-tar-you-do-not-have chain. The old book is frozen,
    backed up, verified and stopped before the pinned candidate is planned, approved and started.

    The approved conversion is conditional on what the plan reports: a book whose migration set
    already matches is returned to service without an approval, only a plan that requests approval
    is answered with the digest it reported, and a plan that stops with an error stops the flow with
    the book held. Rollback stages only after the service is confirmed still stopped - the serving
    container was already stopped once by the replacement flow, and a --rm container is not stopped a
    second time."""
    report = verify(context)
    image_ref, form = pinned_reference(image, "replacement image")
    prior_ref, prior_form = pinned_reference(prior, "prior image")
    if prior_ref == image_ref:
        raise StagingError("The prior image and the candidate image are the same pinned reference: "
                           + prior_ref + ". The freeze, backup and verification must run under the "
                             "release serving the book, and the conversion under the pinned "
                             "candidate: supply two different pinned references.")
    base = report["base_image"]["reference"]
    release = report["release"]
    # Engine-correct offline BUILD flags, deliberately distinct: docker build takes the boolean
    # --pull=false (its --pull never form is not a valid build value) and podman build takes
    # --pull=never. --network=none limits only the network the build steps can use; it is not what
    # keeps a missing base from being fetched. The pull flag is what instructs the engine not to
    # fetch, and base_precheck on an offline host is what confirms the pinned base is already local.
    build_flags = {"podman": ["--pull=never", "--network=none"],
                   "docker": ["--pull=false", "--network=none"]}[engine]
    # Every run never pulls, on both engines: docker run accepts --pull never|missing|always
    # (default missing) and podman run accepts --pull=never, so a missing image fails the run
    # instead of being fetched. Run by the immutable image ID or digest you built or loaded.
    run_pull = ["--pull=never"]
    shared = ["--user", "10001:10001", "--cap-drop=ALL", "--read-only", "--tmpfs", "/tmp",
              "--security-opt", "no-new-privileges"]
    # Every bind names a host directory the operator owns, so each is quoted and required: an unset
    # variable stops the run instead of mounting an empty path into the container.
    profile_bind = ('"${BOOKS_PROFILE_DIR:?BOOKS_PROFILE_DIR must name the operator profile '
                    'directory}"')
    recovery_bind = ('"${BOOKS_RECOVERY_DIR:?BOOKS_RECOVERY_DIR must name the recovery copy '
                     'directory}"')
    rollback_parent = ('${BOOKS_ROLLBACK_PARENT:?BOOKS_ROLLBACK_PARENT must name the private '
                       'parent directory of the new rollback target}')
    rollback_bind = '"' + rollback_parent + '"'
    named_state = "books-state:/var/lib/books"
    named_init = "books-init:/var/lib/books-init"
    # The serving container mounts the recovery destination read-only: it may read but never
    # write a backup. Operator one-shot runs mount it writable to create and validate the copy,
    # and the rollback runs also mount the private parent of the new rollback target.
    serving_mounts = ["-v", named_state, "-v", named_init, "-v", profile_bind + ":/etc/books:ro",
                      "-v", recovery_bind + ":/var/lib/books-recovery:ro"]
    operator_mounts = ["-v", named_state, "-v", named_init, "-v", profile_bind + ":/etc/books:ro",
                       "-v", recovery_bind + ":/var/lib/books-recovery"]
    rollback_mounts = ["-v", named_state, "-v", named_init, "-v", profile_bind + ":/etc/books:ro",
                       "-v", recovery_bind + ":/var/lib/books-recovery",
                       "-v", rollback_bind + ":/var/lib/books-rollback"]
    serving = " ".join([engine, "run", "--rm", "-d", "--name", "books", *run_pull, *shared,
                        "-p", "127.0.0.1:8081:8080", *serving_mounts, image_ref])
    prior_operator = " ".join([engine, "run", "--rm", "-i", "--name", "books-operator", *run_pull,
                               *shared, *operator_mounts, prior_ref])
    candidate_operator = " ".join([engine, "run", "--rm", "-i", "--name", "books-operator",
                                   *run_pull, *shared, *operator_mounts, image_ref])
    rollback_operator = " ".join([engine, "run", "--rm", "-i", "--name", "books-operator",
                                  *run_pull, *shared, *rollback_mounts, image_ref])
    restored_operator = " ".join([engine, "run", "--rm", "-i", "--name", "books-operator",
                                  *run_pull, *shared, *rollback_mounts, prior_ref])
    # The staged rollback target carries its own books directory, installation record and settings
    # staged from the verified copy (deploy/native/return_service.py), so the prior release is
    # pointed at those parts of the target rather than at the live installation's mounts.
    staged_target = rollback_parent + "/<new target directory>"
    restored_serving = " ".join([engine, "run", "--rm", "-d", "--name", "books", *run_pull, *shared,
                                  "-p", "127.0.0.1:8081:8080",
                                  "-v", '"' + staged_target + '/books":/var/lib/books',
                                  "-v", '"' + staged_target + '/init":/var/lib/books-init',
                                  "-v", '"' + staged_target + '/settings":/etc/books:ro',
                                  "-v", recovery_bind + ":/var/lib/books-recovery:ro", prior_ref])
    build = " ".join([engine, "build", *build_flags, "--build-arg", "BOOKS_BASE_IMAGE=" + base,
                      "-f", "deploy/container/Containerfile", "-t", "books-candidate:" + release,
                      str(Path(context))])
    load = engine + " load -i ./books-" + release + ".tar"
    copy = "/var/lib/books-recovery/copy"
    target = "/var/lib/books-rollback/<new target directory>"
    return {
        "engine": engine, "image_form": form, "prior_form": prior_form,
        "candidate_image": image_ref, "prior_image": prior_ref,
        "note": "Offline only: the candidate image is either built from the staged context or "
                "loaded from your own archive - never both in sequence, and never a tar you do "
                "not have. Two pinned images: the prior image runs the freeze, the backup and the "
                "backup verification against the book exactly as it is now, and only the candidate "
                "preflights the replacement, plans the migration, converts against the recorded "
                "approval and returns the book to service. No registry login, no credentials and "
                "no engine socket reach the application. Exactly one container serves the book; "
                "operator commands run as separate one-shot runs against the same volumes, and a "
                "recorded freeze blocks them.",
        "offline_note": "Offline only: every build and every run carries a --pull flag that "
                        "instructs the engine not to fetch. --network=none limits only what the "
                        "build steps can reach: it is not what prevents a base fetch. Confirm the "
                        "pinned base is already local with base_precheck and build on an offline "
                        "host: there is no guarantee a missing base will not be fetched under "
                        "other engine configurations.",
        "base_precheck": engine + " image inspect " + base,
        "volume_precheck": engine + " volume inspect books-state books-init",
        "image_source": {"build": build, "load": load},
        "fresh_install": [
            "# the image declares no VOLUME instruction: create the named volumes yourself first, "
            "with '" + engine + " volume create books-state' and '" + engine
            + " volume create books-init', then confirm both exist",
            engine + " volume inspect books-state books-init",
            candidate_operator + " preflight",
            candidate_operator + " init",
            serving + " start",
        ],
        "replacement": [
            engine + " volume inspect books-state books-init",
            "# both named volumes must already exist: an absent books-state or books-init volume "
            "is a recovery problem, and no run may substitute a fresh empty one for it",
            prior_operator + " freeze 60",
            prior_operator + " backup " + copy,
            prior_operator + " verify-backup " + copy,
            engine + " stop books",
            "# the serving run is --rm, so stopping it already removes that container: do not "
            "remove it again. Confirm nothing still holds the book: " + engine
            + " ps -a --filter name=books must list no Books container",
            "# prepare the pinned candidate now: run image_source.build OR image_source.load, "
            "then '" + engine + " images --digests' to record its immutable ID",
            candidate_operator + " preflight",
            candidate_operator + " migrate-job " + copy,
            "# the plan converts nothing: it rehearses the real migrations on an isolated clone and "
            "reports either 'conversion: not required' (this release and this book already match) or "
            "'conversion: awaiting approval' with the approval digest for this exact book, copy and "
            "migration set. If the plan stops with an error, stop here: nothing was converted, the "
            "book stays held, and the rollback drill is the next step.",
            "# when the plan reports 'conversion: not required' skip the approved conversion step and "
            "go straight from the plan to return-service. Run the next command only when the plan "
            "reports 'conversion: awaiting approval', and then with exactly the digest that plan "
            "reported: a digest carried over from an earlier plan authorizes nothing",
            candidate_operator + " migrate-job " + copy + " <approval digest reported by the plan>",
            candidate_operator + " return-service " + copy,
            serving + " start",
        ],
        "rollback": [
            "# Rollback is taken while the book is still held, before new writes resume. The serving "
            "container was already stopped by the replacement flow, and because that run is --rm "
            "stopping it already removed it: it is not stopped a second time here. Create the private "
            "parent BOOKS_ROLLBACK_PARENT yourself; the target directory itself must not exist yet. "
            "The candidate stages the verified copy into that new target; only the matching prior "
            "release reopens it and retires the failed book's release.",
            engine + " ps -a --filter name=books",
            "# the service must still be stopped BEFORE staging: this must list no Books container. "
            "If one is listed, stop it once, confirm it is gone, and only then stage",
            rollback_operator + " restore " + copy + " " + target,
            restored_operator + " return-restored " + copy + " " + target,
            "# Books does not switch the installation: the restored target is served by the prior "
            "image, pointed at the target's own staged books directory, installation record and "
            "settings, which the restore staged from the verified copy. The target's books part is "
            "mounted at the original /var/lib/books runtime path, because the restored book records "
            "document locators as absolute paths under it, and the retired original stays where it "
            "is, preserved separately.",
            restored_serving + " start",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    build = sub.add_parser("stage", help="assemble a build context offline")
    build.add_argument("--out", required=True)
    build.add_argument("--payload", default=None)
    build.add_argument("--vendor", default=None)
    build.add_argument("--base", default=None)
    check = sub.add_parser("verify", help="re-verify a staged context from its own bytes")
    check.add_argument("--context", required=True)
    check.add_argument("--payload", default=None)
    plan = sub.add_parser("commands", help="print the pinned offline replacement commands")
    plan.add_argument("--context", required=True)
    plan.add_argument("--image", default=None)
    plan.add_argument("--prior", default=None)
    plan.add_argument("--engine", choices=("podman", "docker"), default="podman")
    options = parser.parse_args()
    try:
        if options.mode == "stage":
            payload = options.payload or (ROOT / DEFAULT_PAYLOAD if not options.vendor else None)
            record = stage(options.out, options.base, payload=payload, vendor=options.vendor)
        elif options.mode == "verify":
            record = verify(options.context,
                           payload=ROOT / options.payload if options.payload else None)
        else:
            record = commands(options.context, options.image, options.prior, options.engine)
    except (StagingError, tarfile.TarError, OSError) as problem:
        print("Staging stopped: " + str(problem), file=sys.stderr)
        return 1
    print(json.dumps(record, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
