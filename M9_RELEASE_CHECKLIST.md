# Release smoke tests

These are different exercises and neither substitutes for the other.
Keep a separate, private record of results. BLOCKED means awaiting an operator.

| Exercise | Procedure | Initial status |
| --- | --- | --- |
| Guided fresh-book walkthrough | Use [M13_OWNER_WALKTHROUGH.md](M13_OWNER_WALKTHROUGH.md) with one empty synthetic book and no demo data. Distinct from the practice package rehearsal below. | BLOCKED |
| Practice package rehearsal | Run `python scripts/demo_books.py --check` in the virtual environment. Confirm the backup, PDF and receipt checks pass. | Pending |
| Recovery | Restore to an isolated host. Confirm balances, documents and revocation of previous sessions before enabling access. | Pending |
