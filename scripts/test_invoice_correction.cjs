// M10-010 browser rehearsal of invoice-driven work correction on a disposable,
// loopback-only book. Controls and rules cited from:
//   M10_010_TICKET.md, M10_ROADMAP §Walkthrough/§Acceptance, M10_M13_EXECUTION
//   (M10-003 invoice-correction browser carryover, second tab / stale confirm),
//   DEC-WORK-CORRECTION-006 (dated default + reason), DEC-WORK-RATE-007 (no
//   invented weekend price), DEC-INVOICE-STALE-008 (issued draft stays unissued
//   until amounts are recomputed), DEC-PAY-ORDER-001, V1_PORTABILITY, PERMISSIONS.
// The payments fixture issues three submitted invoices; a submitted invoice is
// corrected through retraction + linked replacement, then the replacement is
// corrected in place (prior PDF preserved). Real page controls only.
const assert = require('node:assert/strict');
const {withBook} = require('./test_weekend_billing.cjs');

async function checkInvoiceCorrection({page, week, scenarioIds}) {
  const [first, second, third] = scenarioIds; // three issued unpaid invoices
  const req = page.context().request;
  const pdf = async (id, version = 1) => {
    const r = await req.get('/invoices/' + id + '/download/?version=' + version);
    const body = await r.body();
    return {status: r.status(), type: r.headers()['content-type'], bytes: body,
            isPdf: body.slice(0, 4).toString() === '%PDF'};
  };
  const versionCells = async () => (await page.locator('td', {hasText: /^v\d+$/}).allInnerTexts()).map(t => t.trim());
  // Hours printed for the invoiced week on the page currently open (frozen snapshot).
  const weekRow = async () => (await page.locator('tr', {hasText: '2026-03-30 to'}).first().innerText()).replace(/\s+/g, ' ');

  // 1. Original submitted invoice: frozen $16000.00 and its prior PDF is readable.
  await page.goto('/invoices/' + first + '/detail/');
  assert.match(await page.innerText('main'), /SUBMITTED/);
  assert.match(await page.innerText('main'), /\$16000\.00/);
  assert.deepEqual(await versionCells(), ['v1']);
  const prior = await pdf(first);
  assert.equal(prior.status, 200);
  assert.equal(prior.type, 'application/pdf');
  assert.ok(prior.isPdf, 'original prior PDF must be a real PDF');

  // 2. A submitted invoice cannot be corrected in place (DEC-INVOICE-STALE-008 /
  //    replacement flow guard). Navigating the correction URL is refused.
  await page.goto('/invoices/' + first + '/correct/');
  assert.match(await page.innerText('body'), /cannot be revised|linked replacement/i);

  // 3. Retract and replace: record a dated external retraction, get a prefilled draft.
  await page.goto('/invoices/' + first + '/detail/');
  await page.getByRole('link', {name: 'Retract and replace'}).click();
  const d = new Date(Date.now() + 3 * 86400000);
  const pad = n => String(n).padStart(2, '0');
  await page.fill('#id_retraction_date', `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T12:00`);
  await page.fill('#id_reference', 'Synthetic retraction rehearsal');
  await page.getByRole('button', {name: /Record retraction/}).click();
  await page.waitForURL(url => /^\/invoices\/\d+\/$/.test(url.pathname));
  const replacement = Number(new URL(page.url()).pathname.split('/')[2]);
  assert.ok(replacement && replacement !== first);
  assert.match(await page.innerText('body'), /This replaces .* earlier invoice/i);
  assert.match(await page.innerText('body'), /Correct selected work or sources/i);

  // 4. Issue the replacement so it carries a real number and PDF (its amounts are
  //    the recomputed current amounts, satisfying the stale-rate issuance gate).
  await page.goto('/invoices/' + replacement + '/finalize/');
  assert.match(await page.innerText('body'), /Check your invoice/);
  assert.match(await page.innerText('body'), /\$16000\.00/);
  await page.getByRole('button', {name: 'Create invoice PDF'}).click();
  await page.waitForURL('/invoices/' + replacement + '/detail/');
  assert.match(await page.innerText('main'), /FINALIZED/);
  assert.deepEqual(await versionCells(), ['v1']);
  const issued = await pdf(replacement);
  assert.equal(issued.status, 200);
  assert.ok(issued.isPdf, 'replacement PDF must be a real PDF');
  assert.match(await weekRow(), /2026-03-30 to 2026-04-05 40\.00/); // printed span, frozen hours

  // 5. Invoice-driven work correction on the issued replacement: a dated change
  //    (DEC-WORK-CORRECTION-006 default) with a reason. 40 -> 42 h at $400.00.
  await page.getByRole('link', {name: 'Correct invoice'}).click();
  const dayField = page.getByLabel(/Day of the hours change for the week of 2026-03-30/);
  const dayChoices = await dayField.locator('option').allInnerTexts();
  assert.ok(dayChoices.some(t => /Sunday, Apr 05/.test(t)),
    'the correction offers the Sunday the stored span really reaches (DEC-WORK-PRINT-003)');
  assert.ok(dayChoices.some(t => /Day unknown/.test(t)),
    'the explicit undated mode is offered (DEC-WORK-CORRECTION-006)');
  assert.equal(await page.getByLabel(/weekend hours at/).count(), 0,
    'no weekend price is invented for a rate version that has none (DEC-WORK-RATE-007)');
  await dayField.selectOption({value: '2026-04-01'});
  await page.getByLabel(/hours at \$400\.00/).fill('42');
  await page.getByLabel(/Reason for this correction/).fill('Two hours belonged to Wednesday Apr 1');
  await page.getByLabel(/no version of this invoice has been sent/).check();
  await page.getByRole('button', {name: 'Review changes'}).click();
  await page.waitForURL(url => /^\/invoice-revisions\/\d+\/$/.test(url.pathname));
  const revision = Number(new URL(page.url()).pathname.split('/')[2]);
  const review = await page.innerText('main');
  assert.match(review, /Review invoice correction/);
  assert.match(review, /2026-03-30 hours at \$400\.00/);
  assert.match(review, /40\.00\s+42\b/);
  assert.match(review, /Affected service weeks/);
  assert.match(review, /\$16000\.00/);
  assert.match(review, /\$16800\.00/);

  // 6. Stale submission in a second tab: both tabs hold the same pending review;
  //    the first confirm applies, the second is refused and changes nothing.
  const tab = await page.context().newPage();
  tab.setDefaultTimeout(6000);
  await tab.goto('/invoice-revisions/' + revision + '/');
  await page.getByRole('button', {name: 'Confirm correction'}).click();
  await page.waitForURL('/invoices/' + replacement + '/detail/');
  assert.match(await page.innerText('body'), /Correction applied/i);
  assert.match(await page.innerText('main'), /\$16800\.00/);
  await tab.getByRole('button', {name: 'Confirm correction'}).click();
  assert.match(await tab.innerText('body'), /already been applied or cancelled/i);
  await tab.close();

  // 7. Prior PDF and corrected document access on the same number: v1 superseded,
  //    v2 current, both real PDFs; the stale attempt added no third version.
  assert.deepEqual(await versionCells(), ['v2', 'v1']);
  const v1 = await pdf(replacement, 1);
  const v2 = await pdf(replacement, 2);
  assert.equal(v1.status, 200);
  assert.ok(v1.isPdf, 'the superseded version is still downloadable');
  assert.deepEqual(v1.bytes, issued.bytes, 'the issued PDF is preserved byte-for-byte (rule 5)');
  assert.equal(v2.status, 200);
  assert.ok(v2.isPdf, 'the corrected version is a new real PDF');
  assert.notDeepEqual(v2.bytes, v1.bytes, 'the replacement document is not a copy of the issued one');
  // The current document names the applied hours; the frozen original does not.
  assert.match(await weekRow(), /2026-03-30 to 2026-04-05 42\.00/);
  // The applied correction stays inspectable from the invoice.
  await page.goto('/invoice-revisions/' + revision + '/');
  const appliedLog = await page.innerText('main');
  assert.match(appliedLog, /saved at confirmation/);
  assert.match(appliedLog, /Two hours belonged to Wednesday Apr 1/);
  // Recorded cosmetic inconsistency (not fixed here: production code is out of this
  // ticket's boundary): the stored proposal keeps the hours exactly as typed in the
  // form, so the applied review prints "40.00 -> 42" while every other surface
  // (invoice page, PDF, week page, database) prints "42.00". The accepted value and
  // the amounts are exact either way, so this rehearsal accepts either rendering.
  assert.match(appliedLog, /40\.00\s+42(\.00)?\b/);
  // The original submitted invoice keeps its own number/PDF and links to the replacement.
  await page.goto('/invoices/' + first + '/detail/');
  assert.match(await page.innerText('body'), /Open linked replacement/);
  assert.deepEqual(await versionCells(), ['v1']);
  assert.match(await weekRow(), /2026-03-30 to 2026-04-05 40\.00/);
  assert.ok((await pdf(first)).isPdf, 'original prior PDF still readable after correction');

  // 8. The correction reached the week: dated adjustment, reason and audit naming.
  await page.goto('/work/' + week + '/');
  assert.match(await page.innerText('main'), /42\.00 hours/);
  assert.match(await page.innerText('main'), /already held by an invoice/i);
  await page.locator('summary', {hasText: 'Saved adjustments'}).click();
  const history = await page.innerText('main');
  assert.match(history, /invoice-work-correction/);
  assert.match(history, /April 1, 2026/);
  assert.match(history, /Two hours belonged to Wednesday Apr 1/);
  assert.match(history, /invoice correction/);

  // 9. The same work cannot be billed twice: a fresh draft does not offer the week.
  await page.goto('/invoices/new/');
  await page.selectOption('#invoice_client', {label: 'Acme Test'});
  await page.getByRole('button', {name: /Continue to work/}).click();
  await page.waitForURL(url => /^\/invoices\/\d+\/$/.test(url.pathname));
  const fresh = Number(new URL(page.url()).pathname.split('/')[2]);
  await page.goto('/invoices/' + fresh + '/?step=work');
  assert.equal(await page.locator('#week_' + week).count(), 0);
  assert.match(await page.innerText('body'), /No more confirmed, unbilled weeks are available/i);

  // 10. The two unrelated issued invoices are untouched: same frozen amount, one
  //     version each, and no correction history invented for them.
  for (const other of [second, third]) {
    await page.goto('/invoices/' + other + '/detail/');
    assert.match(await page.innerText('main'), /\$16000\.00/);
    assert.deepEqual(await versionCells(), ['v1']);
    assert.match(await page.innerText('main'), /No staged corrections/);
  }

  console.log('PASS: prior PDF, in-place refusal, retract+replace, printed Sunday span and no invented weekend price, dated correction with reason, stale second tab, prior PDF byte-identical plus a distinct corrected PDF, applied correction log, week history, no double billing, unrelated invoices unchanged.');
}

withBook(checkInvoiceCorrection, 'payments').catch(error => {console.error(error); process.exitCode = 1;});
