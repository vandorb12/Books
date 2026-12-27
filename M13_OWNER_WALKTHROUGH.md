# M13 · Fresh book owner walkthrough · open

Use a fresh guest and invented data. Results, timings and screenshots belong to the execution record you keep privately. Nothing here is an owner acceptance, production approval or institution-compatibility claim.

The owner path uses only the browser. An operator uses the console in Parts A, G and H. A developer console is not part of either path.

## Two exercises, kept apart

| Exercise | Book | Records | Start |
|---|---|---|---|
| This walkthrough | one empty synthetic book on a disposable installation | only what the owner enters here | fresh browser profile |
| **Try a week of billing** | the disposable practice book | invented records | `START_HERE.html`, then `scripts/demo_books.py` |

Do not run this walkthrough inside the practice book, and do not open the
practice demo in the same browser profile you use here. The practice demo creates
and discards its own book; it never shows this book's records, and this book
never shows the demo's invented ones.

Before starting, keep [User](docs/manuals/User.md) and
[Administrator](docs/manuals/Administrator.md) readable, and open
[M9_RELEASE_CHECKLIST.md](M9_RELEASE_CHECKLIST.md).

## Part A · Installation and first sign-in

1. Commission a disposable Ubuntu guest with synthetic storage. Never point this
   at the owner's book or the owner's documents.
2. From the guest console, confirm the built-in HTTPS link and the public root
   fingerprint as the Trust section describes. Verify HTTPS before pairing.
3. In a fresh browser profile, use the installer's pairing page: installation
   code, business name, password. Expect one owner, one business, and the guide
   invitation marked with the book.
4. Sign in. Expect **Welcome — set up your books** with both **Set up your
   books** and **Explore Books first**.
5. Second pairing denial. In a second browser or a private window, try the
   pairing page again. Expect it closed: no new invitation, no second owner, no
   second book. An unexpected invitation to set up a new book is a reason to
   stop and check the server and storage.

## Part B · The seven steps

Walk the guide and check each step saves on **Continue**, and that
**Back** revisits a saved step without creating a second copy of it.

1. Address and who controls it: the effective Personal or Managed policy is
   named, with the DHCP reservation or static-IP advice and the option to
   continue without either. No policy control appears on this screen.
2. Business details: the name, address, phone and contact details update the
   live **What your customer will see** preview. Blank optional fields drop out.
3. Where you are starting: choose **I want to start billing now** for this run.
4. Invoices: currency shown read-only, terms and payment instructions reviewed,
   the sample invoice uses fictional customer and service details, and the next
   number is previewed without reserving it.
5. Customer, service and rate: reuse an existing client or add one, review the
   hourly rate and its effective date, and confirm no separate engagement
   screen appears.
6. First expected week and reminders: the chosen Monday and the configured
   reminder times are shown. Nothing is confirmed for you.
7. Payment account: add one by nickname, type and business or personal
   ownership, or **Skip for now**. No credentials, account number or opening
   balance are collected.

Then check the exit paths:

- **Explore first.** Choose **Explore Books first** at the invitation. Overview
  shows **Guided setup — resume any time**. Resume and continue.
- **Save and exit.** Leave from a middle step. The checklist shows saved,
  skipped and next. Nothing is lost.
- **Stale submission.** Keep two tabs on the same step open. Save in one tab, then submit the stale copy in the other. Expect **This page is out of date**, no second record, and the current
  progress shown.
- **Skipped steps.** Skip the customer, week and account steps once, then finish
  anyway. Each stays reachable later without restarting setup.

## Part C · Phone and keyboard

Repeat Part B once on a phone width (about 360px) and once with the keyboard
only. Check that each step's fields are reachable with Tab, that Continue,
Back, Skip for now and Save and exit are reachable and named, that a rejected
field is announced with its error, and that the help sidebar's links open in a
new tab and leave your place in the guide intact.

## Part D · Session expiry

Halfway through a step, sign out (or let the session lapse). Expect the sign-in
page, then Overview after signing in again. Resume from the checklist. Check the
step you were on, its saved state, and that no client, rate, week or account was
created twice.

## Part E · Interrupted setup

Close the browser tab during a step. Reopen the address, sign in and resume.
Check the same step is next, earlier saved steps are still saved, and a retried
submission cannot record anything a second time.

## Part F · Finish and the reminders that stay

Choose **Finish setup** once every step is saved or skipped. Expect the personalized
summary built from saved records, one primary next action, direct links for the
tasks you skipped, and a brief silent celebration that does not replay on
refresh and does not appear when a save fails.

Check that after the checklist closes:

- the **Migration reminder** stays on Overview for the billing path, with links
  to review earlier records, opening balances and prior invoices;
- the **First backup reminder** stays until a first Books backup is recorded;
- report coverage notices still name the accounts and dates that remain open.

### Billing before migration

Choose a business account with no reviewed statements. An unused personal
account is excluded from business coverage. Issue one synthetic invoice for new work, restart and
confirm the migration reminder and the incomplete coverage notices are still
there. Then resume the guided review, add overlapping historical coverage, and
confirm Books refuses to mark an already allocated week as covered by the old
invoice. Check that the attempted import creates no duplicate billing and
leaves the issued PDF unchanged.

## Part G · First Books backup · operator commands

Run these on the disposable Ubuntu 26.04 guest as the operator, at the server
console. Use the interpreter shown by `systemctl cat books.service`. The full text is the administrator manual's
First backup section.

    systemctl cat books.service
    sudo -u books /usr/bin/python3.14 -I -B -S /opt/books/server.py status

Expect storage book, maintenance open, ledger match and schema_compatible true.
Record database_head and database_migrations. Stop on a hold, an unmatched
installation record or an incompatible schema: while a hold is recorded the
first-backup command refuses and the Upgrade section's freeze and
`server.py backup` procedure applies instead.

    sudo install -d -m 700 -o books /var/lib/books-staging
    umask 077
    stage=/var/lib/books-staging/$(date +%Y%m%d-%H%M%S)
    sudo -u books /usr/bin/python3.14 -I -B -S /opt/books/server.py first-backup "$stage"
    echo "stage=$stage"

On the first successful run for this guided book, expect verified true, recorded true, members and bytes, and a
snapshot matching the recorded database_head and database_migrations.
setup_marker reads recorded, saved_after_skip if the owner first chose
**Skip for now**, or already_recorded on a repeat. A repeat reports recorded false because the original receipt stays in place.

Verify the copy from its own bytes and keep its hash. Replace STAGE with the
printed path.

    sudo -u books /usr/bin/python3.14 -c "import sqlite3,sys; c=sqlite3.connect('file:' + sys.argv[1] + '?mode=ro', uri=True); print(c.execute('PRAGMA integrity_check').fetchall(), c.execute('PRAGMA foreign_key_check').fetchall())" STAGE/db.sqlite3
    sudo -u books sha256sum STAGE/db.sqlite3

Expect a single ok and an empty foreign-key list. Sign in as the owner and
confirm the **First backup reminder** is gone. A failed or refused attempt cannot
clear that reminder.

Four different protections, and this command covers only the first:

- **Books backup** — a private copy of this book's database and documents on the
  same server. It is not an off-host copy.
- **Off-site copy** — the independent repository copies the Backup section's
  restic procedure makes, with its own retention and check.
- **Restore** — the Restore and Proxmox procedures. The first-backup command
  performs no restore and proves none.
- **Keys** — the installation's certificate authority under /var/lib/books-ca,
  exported and checked as a separate encrypted package under Certificates. The
  Books backup does not carry it.

## Part H · Restoration rehearsal · separate

Rehearse a restore of a verified copy on a clean isolated guest as the Restore
section describes, and separately drill a whole-guest restore as the Proxmox
section describes. Confirm record counts, dated balances, one recent issued
invoice PDF and one stored receipt against saved hashes, and that an old browser
session is refused while a fresh sign-in works. Record the recovered guest stays
isolated until the owner approves it. A completed setup and a recorded first
backup certify neither this rehearsal nor report coverage.

## What must not happen

No automatic posting, no automatic confirmation of a work week, no reserved
invoice number, no duplicate client, rate, engagement, week or account, no
change to an issued PDF, no bank connection, no zeroed unknown balance, no
network or pairing change from a setup screen, and no web action that records a
backup.

## Recording

Record each part as PASS, FAIL, BLOCKED or DEFERRED in the execution record with
the build, host, interpreter and reviewer. `scripts/test_onboarding.cjs` is the
automated Chrome check of the browser path; its run and results are recorded
there, not here. The automated help and manual checks are
`python scripts/test_books.py core.tests_m9 core.tests_m13_001 core.tests_m13_006`.
