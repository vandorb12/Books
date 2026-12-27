# Books administrator manual

## Install · Start a clean practice book

Keep a copy of this file, REMINDERS.md, the approved source revision, requirements and an offline package set with the recovery kit. Record the exact absolute data path, service identity, host name and backup snapshot ID privately. You can read these files during an outage.

Use Python 3.12 or 3.13 with venv, pip and SQLite on local storage. Run from the Books folder. The commands below use a Linux shell. On Windows use .venv\Scripts\python.exe in place of python after creating the environment. Select an empty data directory for every rehearsal. Never point a test at the owner’s book.

    python3.12 -m venv .venv
    . .venv/bin/activate
    python -m pip install -r requirements.txt
    python -m pip check
    export DJANGO_DATA_DIR="$(mktemp -d)/book"
    export DJANGO_DEBUG=1
    export DJANGO_ALLOWED_HOSTS=127.0.0.1
    python manage.py migrate --noinput
    python manage.py check

On Windows PowerShell, use these equivalents in a fresh console.

    py -3.12 -m venv .venv
    .\.venv\Scripts\python.exe -m pip install -r requirements.txt
    .\.venv\Scripts\python.exe -m pip check
    $env:DJANGO_DATA_DIR = Join-Path $env:TEMP ([guid]::NewGuid().ToString())
    $env:DJANGO_DEBUG = '1'
    $env:DJANGO_ALLOWED_HOSTS = '127.0.0.1'
    .\.venv\Scripts\python.exe manage.py migrate --noinput
    .\.venv\Scripts\python.exe manage.py check

Expect migrations to finish and checks to report no issues. Stop on missing dependencies or a database error. Confirm interpreter, absolute path, free space and directory permissions before retrying. For an offline reinstall use pip install --no-index --find-links /path/to/verified-wheels -r requirements.txt with a complete matching wheel set prepared on a connected staging machine. Archive the tested dependency versions as transitive packages can change.

For the disposable demo use python scripts/demo_books.py instead of creating a permanent login. Follow the temporary address and credentials in the console. Stop with Ctrl+C. The demo creates and discards its own book. Run python scripts/demo_books.py --check for a synthetic backup and recovery check.

Open START_HERE.html beside the demo and follow its six steps with the owner. Every record in it is invented. Step 2 practises the report dates: April 1–30 shows $4,000 outstanding and the May 10 cutoff shows $3,850 after the synthetic $150 payment. Step 6 asks the owner to search both manuals. Repeating the steps on a phone width and with the keyboard is part of the rehearsal.

## Owner · Create a login or reset a forgotten password

The browser name is a convenience label. A user can type any name or omit it. Neither a name nor a matching network address proves who used the browser. The short reference in workweek history distinguishes sign-ins. It cannot be used to log in. Treat history and backups as private. Clearing browser cookies can remove a remembered label without changing recorded history.

Confirm the correct book and authorized owner before working in the service environment. Generate a unique password in the owner’s password manager. Supply it only to the creation process. In Bash use a hidden prompt.

    read -rs -p 'New owner password: ' OWNER_PASSWORD
    export OWNER_PASSWORD
    python manage.py create_owner --username owner
    unset OWNER_PASSWORD

In PowerShell 7 use a masked prompt and clear the variable even if the command fails.

    $env:OWNER_PASSWORD = Read-Host 'New owner password' -MaskInput
    try { .\.venv\Scripts\python.exe manage.py create_owner --username owner } finally { Remove-Item Env:OWNER_PASSWORD }

An existing account stays unchanged. A different second owner is refused. For local practice run python manage.py runserver 127.0.0.1:8000 and visit http://127.0.0.1:8000/ in a private window. Expect sign-in before Overview. Sign out and check the same protected page again. Stop the development server with Ctrl+C.

Forgot password? In a trusted console with the same service settings, use the existing username and enter the new password twice.

    python manage.py changepassword owner

Expect a success message. Verify a fresh login and that the old session requires authentication again. If the username is missing, check the database path and restore history before doing anything else. Avoid repeated login attempts while throttled. Never create a second database to fix login trouble.

## Host · Native Linux and LXC deployment plan

Production commissioning is still open. Use a small Linux guest with local persistent storage, a dedicated unprivileged books user, systemd and one web worker. Keep the release under /opt/books, private data under /var/lib/books and protected configuration under /etc/books. Let the service read code and write only its data and required runtime directories. Keep data mode 0700 and the environment file root-owned mode 0600 for systemd. Confirm guest mount persistence and ownership after reboot.

Set DJANGO_DATA_DIR=/var/lib/books, DJANGO_DEBUG=0 and DJANGO_ALLOWED_HOSTS to the explicit internal host names separated by commas. Obtain DJANGO_SECRET_KEY from the owner’s protected secret store. For a new installation generate a long random key once with a password manager and escrow it separately. Keep OWNER_PASSWORD out of the service configuration. Run all checks as the service identity with that environment loaded.

    python manage.py check --deploy
    python manage.py showmigrations --plan
    python manage.py migrate --plan

Resolve every warning before launch. After a verified backup, apply reviewed migrations and verify python manage.py migrate --check. A new empty installation needs initial migration before owner creation.

Use a separately approved and pinned production WSGI server for config.wsgi:application. The project requirements do not install a production web server. Example service settings for a host provisioned with Gunicorn follow. Confirm paths and port with the administrator first.

    [Unit]
    Description=Books
    After=network.target
    [Service]
    User=books
    WorkingDirectory=/opt/books
    EnvironmentFile=/etc/books/books.env
    ExecStart=/opt/books/.venv/bin/gunicorn --workers 1 --bind 127.0.0.1:8010 config.wsgi:application
    Restart=on-failure
    UMask=0077
    [Install]
    WantedBy=multi-user.target

Keep the HTTPS proxy on that host for this loopback example. Restrict entry to LAN/VPN. The proxy must preserve the allowed Host and replace inbound X-Forwarded-Proto with https for TLS requests. Keep the worker port private and never serve the data directory as static files. Test the certificate, HTTP redirect, login, sign-out and private downloads through the proxy. For redirect loops check the forwarded protocol. For a rejected host check the explicit allowlist. Keep debug disabled.

## Trust · Connect a device to built-in HTTPS

Use this procedure for the native preview with built-in HTTPS. Each installation has its own certificate authority. If you chose an existing reverse proxy, use its trusted address and certificate instead. Keep access private. Reserve the guest address in DHCP or use a static address to keep bookmarks stable.

1. Start at the trusted guest console. Find the latest prepared HTTPS links and public root SHA-256 fingerprint. Use an address your device can reach. Keep brackets around IPv6 addresses. A prepared link means the server has chosen an address. Check the service if it does not respond.

    sudo journalctl -b -u books -e
    systemctl status books

2. Obtain the public root on that same guest. Save only the lines from BEGIN CERTIFICATE through END CERTIFICATE, including both markers, in a plain text file named books-root.crt. Never copy the signing key to a client.

    sudo /usr/bin/python3 -I -B -S /opt/books/server.py network-root

3. Verify the file on the receiving device. Compare its certificate SHA-256 against the fingerprint from the trusted console. With OpenSSL use the command below. Ignore case and colon separators. Hashing the text file directly gives a different result. On a mismatch, stop, verify the guest identity, retrieve a fresh copy and compare again.

    openssl x509 -in books-root.crt -noout -fingerprint -sha256

4. Trust only the verified root. A root can authorize certificates for other sites too. Limit trust to the users and devices that need Books. On Windows, open certmgr.msc for the current user. Under Trusted Root Certification Authorities, use Certificates, All Tasks, Import and choose the verified file. On macOS, use Keychain Access to add the file to the login keychain and review its SSL trust settings. If a browser has a separate list of trusted authorities, check its settings as well.

5. Open the console's HTTPS link. Stop on a browser warning. Check the address, clock, certificate and trust store before trying again. Only claim a fresh book once. On another device, repeat the certificate checks and use your existing login. An unexpected invitation to set up a new book is a reason to stop and check the server and storage.

6. To remove trust, return to each store you used, identify this installation's root by its recorded certificate fingerprint and remove only that entry. Check separate browser stores. Restart the browser and verify that the retired certificate is no longer trusted. If trust remains, check for a system-wide or managed copy with your administrator.

## Access · Change server connections

Use the authenticated guest console for connection changes. Keep the console open until you can sign in again. Record the current settings first. Changing the listener interrupts open requests. Check saved results before resubmitting work.

    sudo /usr/bin/python3 -I -B -S /opt/books/books_admin.py access

1. Choose built-in HTTPS to set a private DNS name or clear it for IP access only. Use a name you control. The installer also accepts a name. Keep the original IP link. Review the A and AAAA records on the pairing screen or under Business → Backup readiness and HTTPS certificates. Copy only the reachable addresses into your private DNS. Update them after a lease change. Visit the named HTTPS address on your own device, check the certificate, sign in and check the business before bookmarking it. Keep using the IP if the name fails.
2. For an existing private HTTPS proxy, set the proxy certificate and firewall first. Permit port 8080 only from the proxy. Have it replace forwarded headers and send the configured Host and X-Forwarded-Proto https. Enter that name and the single IPv4 source seen by Books. Test sign-in through the proxy. Manage IPv6 there. When returning to built-in HTTPS, remove the proxy route. Check all private interfaces before authorizing first selection, verify the root fingerprint and trust it on each device. A switch preserves the installation and book. If a restart or login fails, check the service journal at the console and reselect the previous settings.
3. The IPv6 option affects only Books. To turn it off, check the working IPv4 HTTPS link on your device and type its address when prompted. A failed check leaves the current profile intact. Ubuntu, SSH and other services keep their settings.
4. Expert HTTP exposes passwords, sessions and financial records. Use only after pairing, on a private isolated network. The menu requires the full phrase shown. Restarted Books uses the approved IP addresses on port 8081. Login and signed-in pages display a warning. Pairing and web network decisions remain unavailable. Select the same menu item again to restore HTTPS. Verify HTTPS before continuing and change any password exposed to an untrusted network. A browser that remembers HTTPS may reject the HTTP link. Do not bypass browser protections.

For protected configuration instead of the menu, the root operator can place a regular root-owned file at /etc/books/expert-http.json. Allow the service to read it. Neither the file nor its directory may allow group or other writes. Use the current installation_id from /etc/books/installation.json in place of the example. Never copy the pairing or bootstrap fields. Restart books.service after changing the file. Remove this file and restart to return to HTTPS. Do not include it in book recovery.

    {"installation_id":"replace-with-your-installation-id","acknowledgement":"I ACCEPT UNENCRYPTED PASSWORDS AND FINANCIAL DATA"}

Optional local discovery requires an existing Avahi daemon and the system Python D-Bus bindings. Choose a unique name such as books.local and built-in HTTPS. Only enable this service if multicast discovery is appropriate on the approved private interfaces. The first command enables it and the second turns it off. A name conflict or unavailable service leaves the IP link usable. Check the discovery journal and choose another name before retrying. Books never updates your DNS provider.

    sudo systemctl enable --now books-discovery.service
    sudo systemctl disable --now books-discovery.service


## Networks · Approve private connections

With built-in HTTPS, Books follows a changed address on the same approved interface and subnet. New interfaces, VPNs and subnets wait for approval. A gateway or DHCP server change can produce a warning in the service journal. Check unexpected changes with your network administrator. The network timer checks about once a minute. An address change can briefly interrupt the browser connection. Reopen the new link and check the saved result before repeating a form submission.

Personal installations initially allow the owner to review pending networks. Managed installations reserve decisions for the server operator until the operator grants web access. From a device on a working approved network, sign in and open More → Business → Backup readiness and HTTPS certificates → Review private networks. Compare the interface and subnet with the server. Enter your password again to approve or deny one pending entry. Reload if another operator has already acted.

If the browser cannot reach Books, log in at the guest console. The first command opens the network menu. The second lists the policy, approved, missing, denied and pending networks, and decision history. Menu changes and commands work before and after owner pairing.

    sudo /usr/bin/python3 -I -B -S /opt/books/books_admin.py network
    sudo /usr/bin/python3 -I -B -S /opt/books/books_admin.py network status

If several interfaces were present on first startup, select the intended interface at the console. Replace eth0 with the actual interface name. This first selection covers its eligible private subnets. Review them first. An already initialized book can use the menu for individual subnets.

    sudo /usr/bin/python3 -I -B -S /opt/books/service_boot.py select eth0

Direct examples follow. Replace the sample interface and address range. Deny leaves a pending route closed. Revoke stops the running listener before withdrawing approval. This disconnects active users. Books requests a fresh start on the remaining approved routes. Reconsider returns a denied route for review. Neither revoking web permission nor changing administration policy changes bookkeeping access.

    sudo /usr/bin/python3 -I -B -S /opt/books/books_admin.py network approve eth1 10.0.0.0/24
    sudo /usr/bin/python3 -I -B -S /opt/books/books_admin.py network web off

Choose 7, 14, 30 or 60 days for missing network approvals. The default is 30 days. Count from the last observation, including time powered off. A quiet connected network is still present. If the last approval expires, reapprove at the console. For recovery from a whole guest backup, keep it isolated and follow the Proxmox procedure below.

## Certificates · Back up and recover device trust

The standard Linux installation uses a private directory at /var/lib/books-ca on the same disk. An ordinary Books backup omits HTTPS keys. A full guest backup can capture them. Protect that archive and check its contents with the host administrator. Books cannot verify exclusions on the host.

Optional separation is an operator task after installation. The fresh installer refuses a pre-existing /var/lib/books-ca. First export and verify the authority as described below. With the guest isolated and the services stopped, have the administrator migrate that directory to a dedicated persistent volume at the same path. Keep it accessible only to root. Avoid leaving a hidden copy on the original disk. Configure both services to require the mount and confirm the fingerprint after restart. On Proxmox, check backup inclusion for that mount point and test a disconnected restore. Account for older backups separately. See the Proxmox section for guest recovery.

On the native preview, run the following at the authenticated server terminal. Use a unique package name each time. Choose a long, unique passphrase and store it separately. The second command checks the package against this installation's recorded public fingerprint.

    sudo /usr/bin/python3 -I -B -S /opt/books/books_admin.py ca-export first
    sudo /usr/bin/python3 -I -B -S /opt/books/books_admin.py ca-check first

Move the verified first.books-ca file from /var/lib/books-network to private offline storage. Record the public SHA-256 fingerprint separately. Do not include either the passphrase or the private key in a support request.

If the authority is lost, keep the guest isolated. Preserve the original installation profile and network approval record. Stop the timer, refresh service and web service. Preserve any remaining authority directory privately outside its original path. Recovery requires an absent destination and never overwrites an existing directory. If a separate volume is mounted there, recover into the standard layout in isolation first and have the host operator move the verified directory back onto protected storage before restarting.

    sudo systemctl stop books-network-refresh.timer books-network-refresh.service books.service

For a lost key with a safe backup, return the encrypted package to /var/lib/books-network under its original name, root-owned and mode 0600. Check it again and then restore. Use the fingerprint from independent records. Stop on a mismatch.

    sudo /usr/bin/python3 -I -B -S /opt/books/books_admin.py ca-check first
    sudo /usr/bin/python3 -I -B -S /opt/books/books_admin.py ca-restore first

If the key may have leaked, remove the old trust from every device. If the package or passphrase is lost, you can still recover the financial data. To deliberately issue a different root in place of a lost or compromised one, use the following command instead of ca-restore. It requires the recorded old fingerprint and explicit confirmation.

    sudo /usr/bin/python3 -I -B -S /opt/books/books_admin.py ca-replace

Review approved networks before reconnecting. Restart Books and the timer only after checking the restored guest. Verify the public fingerprint and HTTPS link using the Trust section. Enroll every device again after replacement and create a new encrypted recovery package.

    sudo systemctl start books.service books-network-refresh.timer

## Storage · Locate the database and documents

The default checkout data folder is for development. Inspect the effective location and SQLite journal mode in the intended environment.

    python manage.py shell -c "from django.conf import settings; print(settings.DATA_DIR)"
    python manage.py shell -c "from django.db import connection; print(connection.cursor().execute('PRAGMA journal_mode').fetchone())"

Expect the chosen local path and wal. The database is db.sqlite3. Active WAL writes can also live in db.sqlite3-wal alongside db.sqlite3-shm. Leave these together. Keep invoices, receipts, legacy, statement-imports, statement-reconciliation-evidence and any other data folders private. Some appear only after first use. Preserve the complete tree. Several document records contain absolute paths, so plan to restore at the identical absolute location in an isolated guest.

On a lock error check for overlapping writers, full disks and unexpected workers. Stop new writes and preserve the files before diagnosing persistent failures. For a missing attachment check the recorded path, permissions and backup hash. Never substitute a similarly named file.

## Reminders · Check the timer, logs and alerts

Business settings controls two Pacific times. The default first review is Friday at 6 p.m. The follow-up is the first Monday at 9 a.m. after review, only for open weeks. Both refer to the same weekly task. Check a second scan for duplicate tasks and confirm a test week to clear it. Neither prompt confirms a week, posts anything or creates an invoice. The billing reminder runs independently.

Follow the example units in REMINDERS.md. Use the same environment, account and working directory for the web process and timer. Test the command manually before enabling the timer.

    python manage.py scan_reminders
    systemctl daemon-reload
    systemctl enable --now books-reminders.timer
    systemctl list-timers books-reminders.timer
    journalctl -u books-reminders.service -n 30
    journalctl -u books.service -n 30

Expect a successful scan and a fresh Overview timestamp. The timer runs every 15 minutes. Investigate after 30 minutes without success. Check free space, service credentials, migrations and storage access, then rerun the command. It catches up missed work. Use Work and Receivables directly meanwhile.

Configure host monitoring for failed services, stale scans, missed daily backups, low space and failed repository checks. Test delivery to the owner with a simulated failure before launch. Log timestamps, action IDs and errors. Keep financial details, request bodies, document contents, secrets and raw logs out of support messages.

## Backup · Take a daily snapshot

Have the owner supply the encrypted off-host restic repository configuration and password file from protected storage. Keep an independent off-host copy and escrow recovery keys outside both the guest and repository. Backup rotation keeps 30 daily, 12 monthly and 8 annual points. Preserve primary records. A portable business export omits recovery state and may exclude personal activity.

Schedule a quiet daily window. Ensure enough protected staging space. Stop the timer and web service, wait for active reminder and maintenance jobs to finish, then confirm there are no writers. Run the snapshot as the service user with a new private local staging path outside the data root. The parent must already exist.

    systemctl stop books-reminders.timer books.service
    systemctl is-active books-reminders.service
    umask 077
    stage="/var/lib/books-staging/$(date +%Y%m%d-%H%M%S)"
    python scripts/snapshot_books.py /var/lib/books "$stage" --writers-stopped

Expect the reminder service to be inactive before copying. The flag acknowledges that you stopped writers. The helper uses the SQLite backup API, checks integrity and foreign keys and compares copied file hashes. Stop on any error. Treat incomplete staging as unusable and retry in a new directory. Once snapshotting finishes, restart services and check Overview even if the off-host job needs retrying.

    systemctl start books.service books-reminders.timer
    restic backup --tag books "$stage"
    restic snapshots --tag books
    restic check --read-data

Use system privileges only for service administration. Keep the snapshot ID with its build and data path. Schedule repository reads and periodic full recovery drills. With changing stage names, group the dedicated Books snapshots by host and tag when reviewing retention. Inspect a dry run before authorizing rotation after a successful restore.

    restic forget --tag books --group-by host,tags --keep-daily 30 --keep-monthly 12 --keep-yearly 8 --dry-run

If a backup fails alert the owner, preserve the last verified copy and protect local staging until a successful retry. Do not count a local snapshot as disaster recovery. For the guided setup's first Books backup on a native private host, use the First backup section below.

## First backup · Take the guided setup's first Books backup

The guided setup's first Books backup is the same kind of local copy taken on an open book. Only this local command records the first-backup evidence; no browser action can take a backup or mark one complete. It pauses the book briefly, copies the database and documents into a new private directory, verifies the copy from its own bytes, and only then records the evidence. It never overwrites a destination, refuses a path that passes through a link, and refuses a destination inside the book data, the installation record, the settings, the network key storage or the release tree. While a maintenance hold is recorded it refuses: use the freeze and `server.py backup` procedure under Upgrade instead.

Use a native private installation on Ubuntu 26.04 with the interpreter shown by the installed unit. First read the book's state.

    systemctl cat books.service
    sudo -u books /usr/bin/python3.14 -I -B -S /opt/books/server.py status

Expect storage book, maintenance open, ledger match and schema_compatible true. Record the reported database_head and database_migrations. Stop on a hold, an unmatched installation record or an incompatible schema.

Create the private staging parent once, then take the backup as the books service account into a new timestamped directory outside `/var/lib/books`.

    sudo install -d -m 700 -o books /var/lib/books-staging
    umask 077
    stage=/var/lib/books-staging/$(date +%Y%m%d-%H%M%S)
    sudo -u books /usr/bin/python3.14 -I -B -S /opt/books/server.py first-backup "$stage"
    echo "stage=$stage"

On the first successful run for this guided book, expect verified true, recorded true, members and bytes, and a snapshot whose database_head and database_migrations match what status reported. setup_marker reads recorded, saved_after_skip when the owner first chose Skip for now, or already_recorded on a repeat. A repeat reports recorded false because the original receipt stays in place. If the command fails, stop and read the reason. If recording failed after verification, retain the copy and retry with a new destination.

Verify the kept copy from its own bytes and record its hash. Replace STAGE with the printed path.

    sudo -u books /usr/bin/python3.14 -c "import sqlite3,sys; c=sqlite3.connect('file:' + sys.argv[1] + '?mode=ro', uri=True); print(c.execute('PRAGMA integrity_check').fetchall(), c.execute('PRAGMA foreign_key_check').fetchall())" STAGE/db.sqlite3
    sudo -u books sha256sum STAGE/db.sqlite3

Expect a single ok and an empty foreign-key list. Keep the hash privately with the date, build and stage name. Sign in as the owner and confirm Overview no longer shows the First backup reminder.

If you restore this first copy, the reminder may return. Books writes the receipt only after it verifies the copy, so the first snapshot cannot contain its own receipt. Check the restored records first. Once the restored book is back in service, take a new backup to a fresh directory to clear the reminder.

Keep this copy distinct from the other protections. It is a local copy on the same server, not an off-host copy: make the independent off-host copy with the restic procedure above, and follow the Restore and Proxmox sections for a tested restore, which this command does not perform. It carries the book, its signing key and its documents, not the installation's certificate authority under /var/lib/books-ca; export and check that separate recovery package under Certificates. A recorded first-backup marker says Books recorded this local copy — nothing more.

## Restore · Restore backup to a clean guest

Use this procedure for a daily snapshot from snapshot_books.py. A maintenance copy made with server.py backup belongs to the controlled rollback procedure under Upgrade and requires the original held source. Never remove a hold to serve a backup.

For a native M12 installation, keep a protected recovery kit alongside your backup plan. Save the matching software and dependencies, /etc/books/installation.json and /var/lib/books-init/installation.json separately from the daily data snapshot. Preserve the hidden application signing key in the data snapshot. Review network access from the isolated console and recover or replace the certificate authority separately. Keep expert HTTP disabled. A financial snapshot alone does not contain everything needed to bring the server back online.

1. Keep the original guest isolated. Stop writers. Obtain the matching release, dependency set, protected settings, repository credentials and snapshot ID. Recreate the same absolute data location on a different guest with no access to the original files. Keep timers and outbound integrations off.

    restic snapshots --tag books
    restic restore SNAPSHOT_ID --target /srv/books-restore

For a clean Ubuntu 26.04 replacement, restore the matching software before starting services. Installing a fresh setup package normally would initialize a new book. Instead, verify the private package against your saved checksum and extract it without running its installer. The following example uses a root shell on a clean, isolated guest with the required system packages already installed. Stop if an application, settings, unit or account definition already exists. Run the block in a subshell so a failed check stops the sequence.

    (
      set -eu
      umask 077
      test ! -e /opt/books
      test ! -e /etc/books
      test ! -e /var/lib/books
      test ! -e /var/lib/books-init
      test ! -e /usr/lib/sysusers.d/books.conf
      test -z "$(find /etc/systemd/system -maxdepth 1 -name 'books*' -print -quit)"
      mkdir /srv/books-software
      dpkg-deb -x /root/matching-books.deb /srv/books-software
      cd /srv/books-software
      cp -aT opt/books /opt/books
      cp -a etc/systemd/system/books* /etc/systemd/system/
      install -m 644 usr/lib/sysusers.d/books.conf /usr/lib/sysusers.d/books.conf
      systemd-sysusers /usr/lib/sysusers.d/books.conf
      systemctl daemon-reload
    )

Keep /usr/lib/sysusers.d/books.conf in place. Even when the books user already exists, books-identity.service reads that file on startup. If the unit reports a missing books.conf, restore the definition from the same package and retry the unit. Do not run init. Extraction does not register the package with the system package manager or enable startup. Record the exact release used. Restore the separately protected installation profile and ledger, and check ownership for the new service account before preflight. A distribution package alone contains neither your book nor its matching installation ledger.

2. Find the restored timestamped folder under the target. Verify its identity before copying its contents to the original absolute path on the clean guest. The destination must be absent. Example for a service user with suitable permissions and a known restored stage path in RESTORED_STAGE follows.

    test -f "$RESTORED_STAGE/db.sqlite3" && test ! -e /var/lib/books && cp -aT "$RESTORED_STAGE" /var/lib/books

3. Check ownership and private permissions. Restore the matching profile and installation record at their original paths. Never initialize a replacement book. With the restored settings loaded, check integrity and migration state before starting a worker.

    python -c "import os,sqlite3,pathlib; p=pathlib.Path(os.environ['DJANGO_DATA_DIR'])/'db.sqlite3'; c=sqlite3.connect(p.as_uri()+'?mode=ro',uri=True); print(c.execute('PRAGMA integrity_check').fetchall(),c.execute('PRAGMA foreign_key_check').fetchall())"

For the native package, use the matching server.py launcher as the Books service account. Check preflight for the expected identity and compatible schema. Stop on any mismatch, incomplete job or unexpected hold. For a healthy open book, run the following while still isolated, using a new private staging path for the comparison copy. This clears sessions left in the daily snapshot. Confirm that an old browser session cannot access an invoice and sign in again.

    server.py preflight
    server.py freeze
    server.py backup <new private staging path>
    server.py verify-backup <same staging path>
    server.py return-service <same staging path>

For a source checkout with manage.py, check the configured deployment separately.

    python manage.py migrate --check
    python manage.py check --deploy

4. Expect a single ok and an empty foreign key result. Compare record counts, balances and dated reports with the backup record. Sign in on the isolated host and download current and historical PDFs and receipts. Compare sha256sum output against saved hashes. Verify access is denied after sign-out. Check statement evidence and reminder state. Record the snapshot, reviewer, discrepancies and recovery time privately.

5. On any mismatch keep the recovered guest offline. Check paths and build, then rehearse another verified snapshot. Reconcile newer work before approving a switch. Never overwrite newer owner records. Resume one scheduler only after the owner approves the recovered book.

## Proxmox · Restore a whole LXC from a vzdump backup

A full guest restore can bring back old logins, SSH keys, network permissions and scheduled jobs. Books may have no way to detect the rewind. Even a recent backup can predate a VPN revocation. Start from the Proxmox console and keep the restored guest isolated until you have reviewed access.

With built-in HTTPS, a whole-guest backup can include the root signing key under /var/lib/books-ca. Protect the archive and every restored copy as carefully as the live server. The application signing key in a book backup serves a different purpose. If a guest archive may have leaked, keep the copy isolated, remove trust in the exposed root on every device and plan replacement and re-enrollment before reconnecting. A matching fingerprint alone cannot rule out a copied signing key.

1. Preserve the original guest and backup. Record the backup date, original container ID and last known good transaction. From the backup storage in Proxmox, open Backups, select the archive and choose Restore. Use a new, unused container ID. Cancel any overwrite prompt. Leave automatic startup and start after restore off. For a drill, keep the copy isolated for its entire lifetime.

2. Before boot, open the restored container's Network settings and disconnect every adapter, including secondary interfaces. Keep it off live bridges, VPNs and proxies. Under Resources, inspect every mount point. The contents of bind mounts and device mounts are excluded from vzdump. Check backup coverage for other volumes too. Restore missing data to separate storage. Never attach the original writable database or document folders to the copy. Stop here if you cannot verify isolation.

3. Boot the isolated guest. An authorized node administrator can use the Proxmox node shell to enter the copy without the guest password. Replace NEW_ID with the new numeric ID. The restored hostname can match the original. Check the ID and disconnected network before entering. Stop if the root disk belongs to the original.

    pct config NEW_ID
    pct enter NEW_ID

Run the following inside the copy. All six units should be inactive. The status command returns a nonzero exit code when none is active. Review jobs that ran during boot. Network startup may fail while disconnected. Leave the guest isolated across any restart.

    sudo systemctl stop books-reminders.timer books-reminders.service books-network-refresh.timer books-network-refresh.service books-operator.socket books.service
    systemctl is-active books-reminders.timer books-reminders.service books-network-refresh.timer books-network-refresh.service books-operator.socket books.service
    sudo journalctl -b -u books-init.service -u books.service -u books-reminders.service

4. Check the guest clock, installed release, book identity, database, documents, protected settings and separate installation record. Use the interpreter shown by the installed unit. The example uses Ubuntu 26.04. On Ubuntu 24.04 use python3.12 instead.

    systemctl cat books.service
    sudo -u books /usr/bin/python3.14 -I -B -S /opt/books/server.py status

5. Stop on missing storage, a different book, a migration hold or an unexpected blank setup screen. Never initialize a replacement book to clear an error. Compare balances, transaction counts, invoice PDFs and receipts with independent evidence as described under Restore. Reconcile anything entered after the backup before switching.

6. Review access from the console. Compare each interface, address range, firewall rule, VPN membership, trusted proxy and administrator key with current records outside the backup. A full rewind cannot be automatically detected. On a built-in HTTPS installation with the network menu, stop the following services while isolated, then withdraw restored approvals. Review the printed history and confirm only after checking isolation. This also removes web permission. Reapprove only the networks you still intend to use through the server console. Keep revoked or uncertain routes disconnected. Verify fingerprints and review credentials that changed after the snapshot.

    sudo systemctl stop books-network-refresh.timer books-network-refresh.service books.service
    sudo /usr/bin/python3 -I -B -S /opt/books/books_admin.py network review-restore
    sudo /usr/bin/python3 -I -B -S /opt/books/books_admin.py network status

Type ISOLATED only after checking the guest is disconnected. Check that approved is empty, web is false and withdrawn approvals appear in history as revoked. Leave them withdrawn during a drill.

7. Invalidate restored sessions before admitting clients. For a healthy, open, matching M12 installation, use the Upgrade section's freeze, fresh private backup, verify-backup and compatible return-service steps while isolated. Use a new destination. Check the session invalidation result. Never use a plain thaw as a substitute. If the release cannot clear old sessions, stay isolated until you have a tested recovery path.

On Ubuntu 26.04 paste this whole block inside the copy. It creates a sensitive temporary comparison copy on the guest. Keep it protected. This does not replace an independent backup. If a command fails, stop and investigate before retrying. Leave networking and services off.

    sudo -u books bash <<'BOOKS_DR'
    set -e
    umask 077
    work=$(mktemp -d /var/tmp/books-dr-XXXXXXXX)
    books() { /usr/bin/python3.14 -IBS /opt/books/server.py "$@"; }
    books freeze
    books backup "$work/recovery"
    books verify-backup "$work/recovery"
    books return-service "$work/recovery"
    books status
    BOOKS_DR

Check verified is true and the copy_sha256 values agree. Look for reopened and sessions_invalidated. Zero is possible when no sessions were stored. Confirm maintenance is open, ledger is match, identity matches the original and may_start is true. Reopening the book does not start the stopped web service.

8. For a drill, record the results and shut down the copy. For a real cutover, first stop the original and prevent automatic restart. Start the restored service with only a controlled test path. Verify HTTPS, fresh owner login, rejection of an old session and document access. Only then restore approved traffic and start the reminder timer on this guest alone. Record who approved the switch, when and which networks remain blocked.

If you entered the drill copy with pct enter, exit to the node shell first. Replace NEW_ID again. Check for stopped and keep the copy disconnected.

    exit
    pct shutdown NEW_ID
    pct status NEW_ID

## Upgrade · Change releases and roll back

Record the current commit, interpreter, package versions, service configuration and installed release manifest (`cat /opt/books/release.json`). For a schema change, confirm the candidate supports the recorded migration head. The preview lists no supported conversion sources. A matching schema needs no conversion. Run each server.py command as the books service account using the interpreter in the installed unit. On Ubuntu 26.04 replace server.py below with `sudo -u books /usr/bin/python3.14 -I -B -S /opt/books/server.py`. On Ubuntu 24.04 use python3.12 instead.

1. Freeze the book and confirm the hold survives a restart. Requests are refused with the maintenance page, and timers and reminder scans stop.

    server.py freeze
    server.py status

2. Take a verified recovery copy while the book is frozen, into a new private directory outside `/var/lib/books`, then verify it. It carries the book, its signing key and documents, the settings part, the installation record where the book has one, and the release manifest of the release taking the copy, and refuses a truncated or unexplained document rather than a quiet partial copy.

    umask 077
    server.py backup /var/lib/books-staging/$(date +%Y%m%d-%H%M%S)
    server.py verify-backup <that directory>

3. Install the candidate release files and preflight them against the frozen book. It reports the recorded migration head and whether a conversion is required. It writes nothing and never migrates.

    server.py preflight

4. Run the one-shot migration job against the verified copy. Without a digest it rehearses on a private clone and reports an approval digest; run it again with that digest to authorize the conversion. A book whose migration set already matches needs no conversion and nothing is run. The job converts once, validates against the copy, and leaves the book held.

    server.py migrate-job <verified recovery copy>
    server.py migrate-job <verified recovery copy> <approval digest>

5. Return the book to service only through the comparison. It reopens the book exactly once and invalidates pre-change sessions, so stale forms cannot post. A second run finds no hold and refuses.

    server.py return-service <verified recovery copy>

6. If a check fails, or a conversion is refused, keep the freeze and rehearse the clean rollback drill. Stage the verified copy into a new target directory. Install the matching prior release but keep it pointed at the original held source, and run `return-restored` from that prior release with the staged target as its argument. Only after the return succeeds switch the settings, installation record and state to the staged target, then route traffic — never before. Books never switches the installation itself, nothing of the live book is overwritten, and the old release is never pointed at the verified copy or used to serve it. Serve the restored book at the **original absolute runtime path**: put the staged target's book directory where the book was served before (for example `/var/lib/books`) and point the settings, installation record and state there. Several document records carry absolute locators under that path, so serving the target somewhere else leaves stored invoices and receipts unreadable. Keep the retired original where it is, preserved separately: nothing is moved into it or overwritten.

    server.py restore <verified recovery copy> <new target directory>
    server.py return-restored <verified recovery copy> <staged target>

   A staged target keeps its own hold until the matching release returns it. A book installed before this maintenance workflow has no installation anchor, and `restore` stages rollback targets only for books that carry one: for such a book `restore` refuses and names the missing anchor, and the drill stops. Keep the freeze, preserve the frozen book and the verified copy untouched, and switch nothing — there is no manual bypass that points an old release at the verified copy or serves it. A pre-M12 book requires a separately tested restore into clean isolated storage, not this drill.

7. Once a rollback target is returned, the original book's release is retired and names that target. No command reopens the retired book or stages a second target. Its data and recorded job stay intact for inspection. Before routing traffic, verify document reads from the restored book at that path: open a recent issued invoice PDF and a stored receipt, and repeat the document-hash check the Restore section describes. A page that loads while its documents do not is a failed restore.

8. If writes have resumed after a return to service, both restores refuse: preserve the current book and the verified copy, and reconcile with the owner before switching. Retain the evidence of the failed attempt.

Schedule the actual change in a quiet window. `server.py migrate` is inventory only and never applies a migration. Run `python scripts/check_reminder_recovery.py` in a development checkout for the synthetic reminder upgrade probe, and repeat the restore, document-hash, sign-in and balance checks the Restore section describes before routing traffic.
