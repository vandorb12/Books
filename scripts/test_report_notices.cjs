// M11-003. Coverage notices: compact impact, affected accounts, next step,
// evidence inside a keyboard-opened disclosure, opening history visible even
// collapsed, and the judged window named outright. Disposable synthetic books
// only; text assertions at desktop and phone widths.
const assert = require('node:assert/strict');
const {withBook} = require('./test_weekend_billing.cjs');

const en = s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

async function checkNotices({page}) {
  const main = () => page.innerText('main');
  async function fits() {
    const excess = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    assert.ok(excess <= 1, page.url() + ' overflows by ' + excess + 'px');
  }

  // The payments book has a business account with no reviewed statement
  // coverage: every open reason must show impact, account and next step
  // without opening anything, and keep its evidence collapsed.
  for (const width of [1320, 360]) {
    await page.setViewportSize({width, height: 850});
    await page.goto('/reports/trial-balance/');
    const text = await main();
    assert.match(text, /History and reconciliation coverage — this window: Partial/);
    assert.match(text, /Test checking/);
    assert.match(text, /What it means: This account has no reviewed statement coverage/);
    assert.match(text, /Next step: Import and reconcile the statements/);
    assert.match(text, /A wider date range can show more issues/);
    // The reader's full evidence text stays inside the disclosure.
    assert.ok(!text.includes('no currently verified statement coverage'),
              'evidence must be collapsed by default');
    assert.ok(await page.locator('[data-notice-kind="no_reviewed_coverage"]').count() > 0,
              'notice keeps the reader reason code for the next slice');
    await fits();
  }

  // Keyboard: focusing the summary and pressing Enter opens the disclosure,
  // with the accepted reader's own reason text as the evidence, and Enter
  // again collapses it without hiding the impact line.
  await page.setViewportSize({width: 1320, height: 850});
  const summary = page.locator('#coverage-notices details summary').first();
  await summary.focus();
  await page.keyboard.press('Enter');
  await page.waitForFunction(() =>
    document.querySelector('#coverage-notices details').open);
  const opened = await main();
  assert.match(opened, /no currently verified statement coverage anywhere in the requested range/);
  assert.match(opened, /DEC-M6-ANCHOR-001/);
  await page.keyboard.press('Enter');
  await page.waitForFunction(() =>
    !document.querySelector('#coverage-notices details').open);
  const closed = await main();
  assert.ok(!closed.includes('no currently verified statement coverage'));
  assert.match(closed, /What it means: This account has no reviewed statement coverage/);

  // Missing opening history stays visible even while everything is collapsed:
  // this book has no posted event to judge a carried-in span from, so the
  // reader's own note must be plain on the page, not behind a disclosure.
  assert.match(closed, /No cumulative history/);
  assert.match(closed, /Their prior history has not been established by this coverage check/);

  // The opening-history disclosure carries plain claim sentences, never raw
  // internal keys or Python booleans.
  await page.locator('#opening-history details summary').focus();
  await page.keyboard.press('Enter');
  await page.waitForFunction(() =>
    document.querySelector('#opening-history details').open);
  const openingOpened = await page.innerText('#opening-history');
  assert.match(openingOpened, /This judgment never changes a posted amount/);
  assert.ok(!openingOpened.includes('what_this_scope_judges'));
  assert.ok(!openingOpened.includes('checkpoint_is_not_history'));
  assert.ok(!openingOpened.includes('judged:'));
  await fits();

  // Changing April to a wider span names the window the notices judge, so a
  // notice appearing only in the wider view is explained by the dates, not
  // presented as a new problem or a resolved one.
  await page.goto('/reports/trial-balance/?start=2026-04-01&end=2026-04-30');
  assert.match(await page.innerText('#coverage-notices'), /judges April 1\u201330, 2026/);
  await fits();
  await page.goto('/reports/trial-balance/?start=2026-04-01&end=2026-12-31');
  assert.match(await page.innerText('#coverage-notices'),
               /judges April 1 \u2013 December 31, 2026/);
  assert.match(await main(), /changing dates fixes nothing/);
  await fits();

  // The landing carries the same notices section.
  await page.goto('/reports/');
  assert.ok(await page.locator('#coverage-notices').count() === 1);
  await fits();
}

async function checkOpeningHistory({page}) {
  // The plain synthetic book has no posted business event to judge a
  // carried-in span from: the reader's own missing-opening-history note must
  // be visible on the page itself, not behind any disclosure.
  await page.setViewportSize({width: 360, height: 850});
  await page.goto('/reports/trial-balance/');
  const text = await page.innerText('main');
  assert.match(text, /No cumulative history/);
  assert.match(text, /Opening positions may still carry balances/);
  assert.match(text, /Their prior history has not been established by this coverage check/);
  assert.match(text, /not judged here and are never shown as resolved/);
  const excess = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
  assert.ok(excess <= 1, 'phone width overflows by ' + excess + 'px');
}

withBook(checkNotices, 'payments')
  .then(() => withBook(checkOpeningHistory))
  .then(() => console.log('PASS: coverage notices, keyboard disclosure, opening history visible, judged window, desktop and phone.'))
  .catch(error => {console.error(error); process.exitCode = 1;});
