Books v0.1.1 adds mileage invoicing and direct payment accounting.

- Select a dated IRS business rate or a custom engagement rate. The bundled table covers 2025 and 2026, including the July 2026 rate change.
- Choose trips to bill. Rates follow the trip date. The PDF groups fractional miles by rate and rounds the combined mileage charge once.
- Review a proportional split for partial payments and adjust it before posting. Client Mileage Income is tracked separately on account 4110. Applying the receipt does not post income twice.

[Billing and receipt walkthrough](https://github.com/vandorb12/Books/blob/v0.1.1/MILEAGE.md) · [Ubuntu LXC upgrade guide](https://github.com/vandorb12/Books/blob/v0.1.1/UPGRADE-0.1.1.md)

**Existing installations:** Back up your container and any separate book storage before upgrading. Test on an isolated restore. The included updater targets the original browser-installed Ubuntu 26.04 v0.1 layout. It stages changes, verifies a recovery copy and rehearses conversion before asking you to proceed. The previous installer still installs v0.1. This is a source release.

**Scope:** Direct mileage receipts only. Advances and correction credits cannot fund mileage invoices. No tax deduction or automated mileage-rate refresh. The upgrade was rehearsed on synthetic storage, including Ubuntu WSL. An actual Proxmox cutover has not been verified.
