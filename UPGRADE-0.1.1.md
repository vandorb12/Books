# Upgrade an existing Books v0.1 Ubuntu LXC

This procedure covers the Ubuntu 26.04 container produced by the Books v0.1
browser installer. The updater expects Python 3.14, books.service, the
original application under /opt/books and a database at migration 0070.
It does not replace the OS, recreate the container or install dependencies.
Do not use the fresh installer or initialize an existing book.

## Before starting

1. Schedule downtime. Finish saves, sign out, and keep other users out.
   Record the last invoice number, outstanding balances and a few trip dates.
2. In Proxmox, inspect the container's Resources and backup coverage.
   Include the root filesystem and all volumes that hold Books data.
   Separately back up external or bind-mounted storage. Keep the application,
   /etc/books, /var/lib/books, /var/lib/books-init and network identity
   material together. Protect copies as sensitive financial data.
3. Take a full stopped-container backup to independent storage. Verify
   the job completed. Restore to a separate isolated container with a new ID,
   disconnected network and separate copies of any mounted storage. Never
   point the test container at the live book. Test the upgrade there first.
4. Start the container and check disk space. Allow room for the staged
   application, full recovery copy, rehearsal and SQLite writes.

## Run inside the guest as root

Use the versioned source archive. If the test container has no internet,
transfer the downloaded archive into the guest instead. Check the archive
against the published release before running its code.

```sh
set -e
work=$(mktemp -d)
cd "$work"
curl -fL https://github.com/vandorb12/Books/archive/refs/tags/v0.1.1.tar.gz -o Books.tar.gz
tar -xzf Books.tar.gz
cd Books-0.1.1
/usr/bin/python3.14 -I -B -S deploy/native/upgrade_v011.py
```

Confirm the external backup only after you have verified it. The updater
stages the changed files, preserves the installed runtime, pauses timers,
freezes the book, stops the service, and verifies a second private backup.
It rehearses 0071 and 0072 on a copy. Save the recovery location it prints.
Only type **UPGRADE** after a successful rehearsal. The maintenance job
rechecks the approved plan before converting, then compares the book and
documents to the baseline before reopening. The updater keeps the old
application at /opt/books-v0.1-before-0.1.1.

## Verify before resuming work

Sign in again. Open a historic PDF and check your last invoice, unpaid
balances, trips, receipts and payment history. Confirm the original owner
account, HTTPS identity and reminder schedule. Run these guest checks.

```sh
systemctl is-active books.service
runuser -u books -- /usr/bin/python3.14 -I -B -S /opt/books/server.py status
```

Expect migration 0072_mileage_income and an open book. Existing trip
selections retain their unpriced status. Follow [Mileage](MILEAGE.md)
for new charges. Retain the backups after the test.

## If anything fails

Stop and record the exact message. Preserve both copies, the staged
application and the printed recovery path. Do not delete a hold, run
init, force a thaw, replace only the database, or run old code against a
converted database. Before new writes, recover by restoring the complete
verified pre-upgrade container and matching external volumes to an isolated
target. Verify identity and documents before switching back, with only one
writer. If any new work has been recorded, preserve that state and reconcile
the changes before considering a restore. A restore alone would lose them.
