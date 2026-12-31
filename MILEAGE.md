# Mileage invoice preview for Books v0.1

This change covers invoicing. Payment application for invoices with a
mileage charge is blocked pending separate mileage income posting. If you
need to apply a payment immediately, wait for that support before issuing.
No vehicle deduction is calculated.

1. Open **More → Engagements → Mileage rates** on the relevant engagement.
   Choose **IRS business** or **Custom** and set the start date on or before
   the first covered trip. Save the terms. A later start date begins a new
   period. Use **Log only** to end billing. Review before saving. A saved
   start date cannot be overwritten.
2. In **More → Mileage**, check the trip date, client, engagement and miles.
   A trip without an engagement or matching rate remains in the log.
3. In the draft expenses step, check **Bill** only for trips to charge.
   Choose **Save selected items** and inspect **View mileage support**.
   Old support-only selections keep their original status. To charge one,
   remove it from the ordinary draft and explicitly select it for billing.
4. Check the mileage line and invoice total before issuing. The invoice PDF
   shows miles grouped by rate. Route and purpose stay in the support view.

The bundled [IRS business table](https://www.irs.gov/tax-professionals/standard-mileage-rates)
covers 2025 and 2026 only. There is no online refresh. The trip date selects
the rate, even when entered later. Selected rates are saved with the draft.
Two one-mile trips in June 2026 plus 12.50 miles in July cost
(2 × $0.725) + (12.50 × $0.760) = $10.95. Books rounds the combined mileage
once to cents, with half cents rounded up.

## Installation boundary

This source preview adds Django migration 0071. It creates a dated policy
table and adds empty pricing metadata to existing trip allocations. It
does not reprice existing records. Test on a separate restored copy first.
Use the same Python environment and data directory as that copy and run
`python manage.py migrate` before starting the updated application.
Inspect a draft, its PDF and a historical invoice before using the patch.
Keep the original database and document storage together with the prior
code for rollback. The original v0.1 download is unchanged.
