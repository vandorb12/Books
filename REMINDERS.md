# Running Books reminders

By default, review a Monday–Sunday week on Friday at 6 p.m. Pacific.
If it is still open, the same task shows a follow-up on Monday at 9 a.m.
Change either weekday and time in Business settings. The follow-up uses
the first matching time after the initial review. Snooze keeps the task
quiet. Skipped and confirmed weeks leave the queue. Repeated scans update
the same weekly occurrence. No hours are confirmed or invoiced by a scan.

Overview checks current work when opened. No mail or bank connection is
needed. The optional timer records local occurrences and job health only.
Run the command below as the Books service account with the same protected
settings, virtual environment and data directory as the web application.

    python manage.py scan_reminders

Example /etc/systemd/system/books-reminders.service

    [Unit]
    Description=Check Books reminders
    [Service]
    Type=oneshot
    User=books
    WorkingDirectory=/opt/books
    EnvironmentFile=/etc/books/books.env
    ExecStart=/opt/books/.venv/bin/python manage.py scan_reminders
    NoNewPrivileges=true

Example /etc/systemd/system/books-reminders.timer

    [Unit]
    Description=Refresh Books reminder state
    [Timer]
    OnBootSec=2min
    OnCalendar=*:0/15
    Persistent=true
    [Install]
    WantedBy=timers.target

Check the paths and protected environment before installation. After migration,
run the command manually. Check the Overview timestamp, then use
`systemctl enable --now books-reminders.timer` on the chosen host.
Inspect with `systemctl list-timers books-reminders.timer` and
`journalctl -u books-reminders.service`. Disable with
`systemctl disable --now books-reminders.timer` and wait for any active run.

A scan older than 30 minutes merits investigation. If a run fails, check
storage and permissions, then repeat it. A run rereads all current work,
coalescing missed billing cycles. A partial batch cannot mark a run successful.
Occurrence history stays in SQLite and never feeds the visible list. Use
Work, Invoices, Receivables and Reports directly during recovery. Preserve
the database and protected documents together before upgrade or rollback.
Never overwrite newer owner changes with an old snapshot. No pruning is
scheduled. Host restart, service permissions and failure alerts still need
verification on the eventual deployment host.
