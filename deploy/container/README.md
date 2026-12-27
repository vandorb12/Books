# Books container reference

This secondary, offline recipe is for evaluation. The [native build](../../NATIVE_INSTALL.md) targets Ubuntu 26.04. No supported release pair is declared.

It reuses the native application layout and the native launcher unchanged: `/opt/books` plus
`server.py preflight|init|new|start|status|freeze|backup|verify-backup|migrate-job|return-service|restore|return-restored`.
No container-specific initialization, migration or writer logic is duplicated here.

## Engine availability (recorded, not assumed)

Checked on 2026-12-19 on the two hosts available to this ticket:

| Host | `podman` | `docker` | `docker-compose` / `podman-compose` | Result |
|---|---|---|---|---|
| Windows 11 development host | absent | absent | absent | no engine, no daemon, no pull performed |
| WSL `Ubuntu-24.04` guest (`wsl.exe -d Ubuntu-24.04 --exec sh -c "command -v podman docker docker-compose podman-compose"`) | absent | absent | absent | no engine, no daemon, no pull performed |

The later Multipass rehearsal used Docker 29.1.3 and Podman 4.9.3 with rootful
engines, UID 10001 processes and no container network. Both built offline, saved
and reloaded the candidate, mounted persistent volumes, replaced a pinned image
and restored to separate storage. The source stayed retired after rollback.
The automated tests in `core/tests_m12_006.py` still run without an engine.

## Persistent state: three mounts, one writer

| Mount | Path | Contents |
|---|---|---|
| `books-state` volume | `/var/lib/books` | the book: `db.sqlite3` plus WAL sidecars, documents, `.signing-key`, `.initialized`, maintenance records |
| `books-init` volume | `/var/lib/books-init` | `installation.json`, the consumed one-time installer record, kept **outside** book storage |
| operator bind, read-only | `/etc/books` | `installation.json` profile (host, proxy, pairing hash); supplied by the operator, never baked into the image |
| recovery bind | `/var/lib/books-recovery` | the operator's backup/recovery copies. **Read-only for the serving container** (it never writes a backup); only a separate operator one-shot run mounts it writable |

The image declares **no `VOLUME` instruction**. A `VOLUME` would let the engine silently create an
anonymous volume for any mount the operator forgot; an anonymous `books-init` volume would replace
the consumed installer record with an empty one and re-arm initialization on storage that vanishes
when the container is removed. Instead the private directories are baked `0700` owned by the service
uid so a correctly mounted named volume inherits private ownership, and a mount the operator forgot
is not silently replaced - the launcher refuses the state it finds.

Code in the image is replaceable; these three are the installation. If you bind-mount host
directories instead of named volumes, prepare them yourself as private (`0700`, owned by the uid
the container runs as): the launcher refuses group- or other-accessible book storage, signing
key, initialization record or installation record, and it will not repair host ownership. Every
host path in the reference commands is a **quoted, required** variable â€” `"${BOOKS_PROFILE_DIR:?â€¦}"`,
`"${BOOKS_RECOVERY_DIR:?â€¦}"` and `"${BOOKS_ROLLBACK_PARENT:?â€¦}"` â€” so an unset variable stops the
run instead of mounting an empty path, and a path with spaces stays one path. SQLite
stays on a local
volume (never NFS/SMB), the web process runs as one unprivileged worker (`uid 10001`,
`--cap-drop=ALL`, `--read-only` rootfs, `no-new-privileges`, no `--privileged`, no engine
socket, no registry credentials, no credentials on the command line). Exactly one container
serves the book: the launcher takes an exclusive writer lock inside book storage, so a second
`start` refuses with "Another Books instance is already serving this book."

## Stage the build context offline

```
python deploy/container/stage.py stage --out ../books-container-context \
    --payload dist/native/Books-Ubuntu.payload --base <name@sha256:<64 hex> | sha256:<64 hex>>
```

`--base` is required and must be **the pinned reference or immutable image ID you supply**:
there is no default base, no `:latest`, no mutable tag and no digest invented by Books.
Staging refuses a missing local vendor source, a vendor set that is not the pinned approved set
in `deploy/native/requirements-linux-amd64.txt`, a payload whose pinned requirement list
differs from this source tree, and unsafe vendor members (links, devices, escaping paths). The
application is always staged from **this** source tree; the payload's own application copies are
compared and reported in `staged.json` (`app_members_differing_from_this_source`) but never
staged, so a stale payload cannot put a stale app in an image. The checked-in
`dist/native/Books-Ubuntu.payload` currently diverges from this source tree in its application
members while carrying the matching pinned vendor, so it is usable as a vendor source only â€”
rebuild the payload for a release build.

```
python deploy/container/stage.py verify --context ../books-container-context
```

re-verifies the context from its own bytes: every staged application file, the aggregate vendor
digest, the pinned base reference, and (with `--payload`) the payload hash it came from.

## Build and replace a pinned image offline

```
python deploy/container/stage.py commands --context ../books-container-context \
    --image <candidate: sha256:<64 hex> | name@sha256:<64 hex>> \
    --prior <the pinned image now serving the book> --engine podman|docker
```

`--image` is the pinned **candidate** and `--prior` is the pinned image that is **currently serving
the book**. Both are required, both must be digest-pinned or immutable image IDs, and they must be
**different references**: the freeze, the backup and the backup verification run under the prior
release, and only the candidate converts the book. `commands` refuses an absent or mutable
reference, and refuses a plan that would handle the old book with the candidate image. Books
performs none of it (DEC-UPGRADE-001): no release server, no automatic pull, no install, no
elevation.

* `base_precheck` â€” `image inspect <pinned base>`. Confirm the pinned base is **already local**
  before building. Every build and every run carries a `--pull` flag that instructs the engine not
  to fetch; `--network=none` limits only the network the build steps can use and is **not** what
  prevents a base fetch. There is no guarantee a missing base will not be fetched under other
  engine configurations, so build on an **offline** host.
* `volume_precheck` â€” `volume inspect books-state books-init`. Both named volumes must **already
  exist** before a replacement touches anything: an absent `books-state` or `books-init` volume is a
  recovery problem, and no run may substitute a fresh empty one for it. It is the first executable
  step of the replacement flow, and a blank installation creates its volumes explicitly first.
* `image_source.build` **or** `image_source.load` â€” alternatives, not a chain. Build the candidate
  from the staged context, **or** load it from your own `./books-<release>.tar`; never build and
  then load a tar you do not have. The build flags stay engine-specific: `--pull=never
  --network=none` (Podman) or `--pull=false --network=none` (Docker â€” Docker's `--pull never` form
  is not a valid `build` value). Then `images --digests` records the candidate's immutable ID.
* `fresh_install` â€” only a brand-new blank installation: create and inspect the named volumes,
  then `preflight`, `init`, `start`. `init` appears here and nowhere else.
* `replacement` â€” the upgrade flow, in order: `volume inspect` â†’ **prior image** `freeze` â†’
  `backup` â†’ `verify-backup` â†’ `stop` the old serving container (the serving run is `--rm`, so
  stopping it already removes it: there is no separate `rm` step, and you confirm with `ps -a
  --filter name=books` that nothing still holds the book) â†’ prepare the pinned candidate
  (`image_source.build` **or** `image_source.load`) â†’ **candidate** `preflight` â†’ `migrate-job`
  (plan only: it rehearses on an isolated clone, converts nothing, and reports either
  `conversion: not required` â€” this release and this book already match â€” or `conversion: awaiting
  approval` with the approval digest for this exact book, copy and migration set) â†’ `migrate-job
  <copy> <approval digest>`, **only when the plan requested approval** and with exactly the digest
  that plan reported; when the plan reports no conversion required, skip that step and go straight
  to `return-service` â†’ `return-service` â†’ `start`. A plan that stops with an error stops the flow:
  nothing was converted and the book stays held for the rollback drill. It never initializes.
* `rollback` â€” taken while the book is still held, before new writes resume. The serving container
  was already stopped by the replacement flow, and because that run is `--rm` stopping it already
  removed it: **it is not stopped a second time**. The flow begins by confirming the service is
  **still stopped** (`ps -a --filter name=books` must list no Books container; if one is listed,
  stop it once, confirm it is gone, and only then stage). The **candidate** then stages the verified
  copy into a new private target (`restore`), and only the **prior** release reopens that target
  (`return-restored`) and serves it, because the manifest and migration tree
  running in that command must be the ones the copy declares (`deploy/native/return_service.py`).
  The staged target carries its own `books` directory, `init/installation.json` and
  `settings/installation.json` staged from the copy, so the prior serving run mounts those parts of
  `BOOKS_ROLLBACK_PARENT` instead of the live installation's mounts â€” its `books` part at the
  original `/var/lib/books` runtime path, because the restored book records its document locators as
  absolute paths under that path. The retired original stays where it is, preserved separately.
  Books does not switch the installation.
* Every `run` never pulls, on **both** engines: `run --pull=never` (Docker's `run` accepts
  `--pull never|missing|always`, default `missing`, so the flag is required here rather than
  assumed). A missing image fails the run instead of being fetched, so run by the immutable image
  ID or digest you already built or loaded locally and recorded with `images --digests`.

Compose behaves the same way â€” `deploy/container/compose.example.yaml` sets `pull_policy: never`,
refuses to start unless `BOOKS_IMAGE_REF` is set (together with `BOOKS_PROFILE_DIR` and
`BOOKS_RECOVERY_DIR`), declares the `books-state`/`books-init` volumes `external: true` with the
same names the CLI uses so it never silently creates an empty volume for a replacement, and mounts
the recovery destination read-only on the serving container.

## Proxy and the trusted proxy IP

The launcher serves only requests whose source address equals the exact `proxy` IP recorded in the
profile, over HTTPS (`config/native_wsgi.py`, `installation.load_profile` â€” "Expected one trusted
proxy IP"). Inside a container `127.0.0.1`/`127.0.0.53` is the **container's own loopback**, not the
host. A published port such as `127.0.0.1:8081:8080` binds the *host's* loopback, but the connection
the container sees arrives from the host gateway on the container network (for example the Docker
bridge gateway or the host address on Podman's default network) â€” never from `127.*` inside the
container. So a profile that records `proxy: 127.0.0.1` will not match traffic arriving through the
published port, and the request is refused with 403. Record the **exact address the container sees**
as the proxy, and terminate HTTPS at that proxy so `X-Forwarded-Proto: https` is set. The trusted
proxy IP is a per-installation fact supplied by the operator; Books never infers it.

## Explicit initialization, migration and recovery

Startup never creates a book and never migrates. The default command is `preflight`, which
writes nothing.

1. `preflight` â€” recognized identity, recorded migration set, and every reason startup is
   blocked. A **missing** state volume reports `storage: "missing"`, an **empty** one
   `storage: "blank"`, a **partial** one `incomplete`, and a **foreign** book (a database from
   another installation, or a book that does not match the recorded installation) is refused by
   identity. Each refusal stops before initialization and names the recovery action.
2. `init` (or `new`) â€” the only way a blank installation becomes a book, and only with a
   prepared installer profile carrying the one-time authorization. Wiping or forgetting the
   state volume does **not** re-arm that installer: the consumed record in `books-init` makes
   the next `init` refuse, so a missing mount is never mistaken for an invitation to create
   another owner.
3. `start` â€” serves only a recognized, exactly compatible book, holding the writer lock; a
   recorded maintenance hold serves the 503 maintenance page instead.
4. Upgrade flow, in order, on the **old** book first and under the **prior pinned image** that is
   serving it: `volume inspect books-state books-init` (both must already exist) â†’ `freeze` â†’
   `backup <recovery dir>` â†’ `verify-backup` â†’ `stop` the old serving container, which is `--rm`
   and therefore already removed by stopping it (there is no `rm` step to repeat, and no later flow
   stops it a second time). Only then is the pinned candidate prepared, and only the **candidate
   image** runs `preflight` â†’ `migrate-job <recovery copy>` (the plan: it rehearses and converts
   nothing, and reports either `conversion: not required` or `conversion: awaiting approval` with the
   approval digest) â†’ `migrate-job <recovery copy> <approval digest>`, **only when the plan requested
   approval** and with exactly the digest that plan reported â€” when the plan reports no conversion
   required this step is skipped and the next command is `return-service` â€” â†’ `return-service
   <recovery copy>` â†’ `start`. A plan that stops with an error stops the flow, with nothing converted
   and the book held. The upgrade flow never runs `init`; `init` belongs only to a brand-new blank
   installation. Rollback stages with the candidate (`restore <recovery copy> <new target>`, a new
   directory inside the private `BOOKS_ROLLBACK_PARENT` you created, and only after `ps -a --filter
   name=books` confirms nothing is still serving) and is returned to service by the **prior** release
   alone: `return-restored <recovery copy> <target>`, then serving that target with the prior image,
   with the target's own staged `books` part mounted at the original `/var/lib/books` runtime path so
   the restored book's absolute document locators still resolve, while the retired original is
   preserved separately where it is. All of them are local operator runs against the same volumes, run
   one at a time; the book stays held until validation passes, and only the operator run mounts
   the recovery destination writable.
5. Reminders: the image carries no scheduler and Books never self-schedules. Run
   `server.py scan_reminders` as a separate short-lived run from the host's own scheduler
   (cron, a quadlet timer, a host systemd timer) against the same state volume. A recorded
   freeze blocks it.

## What this ticket verified, and what stays open

Verified offline against disposable synthetic fixtures (Windows and the Ubuntu WSL guest):
staging refuses an unpinned or absent base, a missing vendor source, a vendor set that is not
the pinned approved set, a mismatched pinned requirement list, unsafe vendor members and a
tampered context; staging is reproducible and verifiable from its own bytes; the printed operator
plan refuses an absent, unpinned or candidate-identical **prior** image, runs the freeze, backup
and backup verification under the prior image and only the preflight, migration plan, approved
conversion and return to service under the candidate, requires the plan before the approved
conversion and the return to service, instructs the operator to skip the approved conversion when the
plan reports `conversion: not required`, to supply a digest only for an approval the plan actually
requested, and to stop the flow when the plan errors, never pulls on any run for either engine while
keeping the build flags engine-specific, inspects the existing named volumes before a replacement
touches the
book, stops the `--rm` serving container once without repeating a remove step, requires a rollback to
confirm the service is still stopped before it stages anything, quotes every host bind as
a required variable, and stages a rollback with the candidate while reopening it under the prior
release at the original runtime path; the real launcher
entrypoint refuses a missing, empty, incomplete or foreign volume, refuses a second writer,
initializes a blank installation only explicitly, and keeps the consumed installer record
outside book storage; the packaged `/opt/books` layout with the bundled vendor runs the same
entrypoint with the isolated interpreter flags.

Rootless UID mapping, Compose orchestration and schema-changing release
pairs are **not verified**. The engine drills exercised the launcher directly.
See `M12_TICKETS.md` 006 and 007 before making a platform support claim.
