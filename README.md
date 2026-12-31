# Books

**v0.1.1 mileage invoice preview · Self-hosted bookkeeping for a sole proprietor**

See [Mileage invoicing](MILEAGE.md) for setup and limits. Payment application
for invoices with billed mileage is blocked in this preview.

Books helps you answer three questions when you open your books. What work
can I bill? Who still owes me money? Which transactions need my attention?

It runs in a browser on a private network, with Django and SQLite on the
server. This first public preview ships as source. Use invented data
while you evaluate it. There is no supported upgrade from an earlier build.

## Try a week of billing

The practice book runs on this computer and disappears when you stop it.
You need Python 3.12 or 3.13 and internet access for the package install.

**Windows** · Extract the source ZIP, open `START_HERE.html` for the
walkthrough, then run `Try Books.cmd`. Or use PowerShell in the project folder.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe scripts\demo_books.py --open
```

**Linux and macOS** · From the project folder with Python 3.12 available,

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python scripts/demo_books.py --open
```

Sign in with the temporary credentials printed in your terminal. Open
**Continue draft** and expand **View weeks**. Two weeks are already
reserved. A third is confirmed and ready to bill. Follow the
[walkthrough](START_HERE.html) locally, then press Ctrl+C to discard the demo.

## What you can do

| Task | How Books handles it |
| --- | --- |
| Track work | Review a month, confirm a standard week or enter daily hours. Keep a reason for corrections. |
| Bill a client | Create an invoice, save the PDF and follow up on outstanding balances. |
| Record a payment | Apply full or partial payments. An unpaid invoice stays out of cash-basis income. |
| Review statements | Import CSVs, match existing activity, pair transfers and split mixed purchases. |
| Close the month | Reconcile balances, review reports and export the book with its supporting records. |

## Find your way around

- [User manual](docs/manuals/User.md) · Day-to-day bookkeeping and corrections.
- [Administrator manual](docs/manuals/Administrator.md) · Setup, access, backups and recovery.
- **Offline search** · Open `docs/manuals/Books.html` after extracting the source.
- [Native build](NATIVE_INSTALL.md) · Build your own Ubuntu 26.04 amd64 package or Proxmox template.
- [Fresh-book walkthrough](M13_OWNER_WALKTHROUGH.md) · Test a blank installation separately from the demo.

The native target is a fresh Ubuntu 26.04 amd64 guest on a private LAN or
VPN. Never expose the development server or demo. Check the HTTPS fingerprint,
protect your keys and test an independently stored backup before relying on
any records. This preview is intended for evaluation. Check accounting and
tax treatment with a qualified professional.

## Test from source

Activate the virtual environment you created above. Use synthetic data only.

```sh
python scripts/demo_books.py --check
python scripts/test_books.py
```

The first check exercises the demo, backup and restore. The second runs the
Django suite. Platform-specific tests and checks requiring historical commits,
private planning records or locally built payloads can skip in a source checkout.
Historical milestone numbers in the tests are development references.

## Project

[Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [Notices](NOTICE.md) · [Changes](CHANGELOG.md)

Books and its original manuals are distributed under [AGPL-3.0-only](LICENSE).
Third-party dependencies retain their own licenses.
