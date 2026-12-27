// A disposable book with three $16k invoices due in 30, 15 and 45 days.
const assert = require('node:assert/strict');
const {withBook} = require('./test_weekend_billing.cjs');

async function checkPayments({page, scenarioIds}) {
  const [first, second, third, receipt, other] = scenarioIds;
  const apply = id => '/payments/' + id + '/apply/';
  const detail = id => '/payments/' + id + '/';
  const field = id => '#id_apply_' + id;
  const amount = async id => Number((await page.inputValue(field(id))).replaceAll(',', ''));
  const suggest = () => page.getByRole('button', {name:/suggest earliest due first/i}).click();
  const confirm = p => p.getByRole('button', {name:/check and save/i}).click();
  const tab = await page.context().newPage();
  tab.setDefaultTimeout(6000);
  await page.goto(apply(receipt));
  await suggest();
  assert.equal(await amount(second), 16000);
  assert.equal(await amount(first), 4000);
  assert.equal(await amount(third), 0);
  await tab.goto(detail(receipt));
  assert.match(await tab.innerText('main'), /Available: \$20000\.00/);
  // A second receipt reduces the balance of the first invoice. The old
  // $4k suggestion still fits, but no longer reflects what we reviewed.
  await tab.goto(apply(other));
  await tab.fill(field(first), '100');
  await confirm(tab);
  await tab.waitForURL(url => url.pathname === detail(other));
  await confirm(page);
  assert.match(await page.innerText('body'), /book changed after this split was suggested/i);
  await tab.goto(detail(receipt));
  assert.match(await tab.innerText('main'), /Available: \$20000\.00/);
  await page.setViewportSize({width:360, height:850});
  await page.goto(apply(receipt));
  await suggest();
  await page.fill(field(third), '16000');
  await suggest();
  assert.equal(await amount(third), 16000);
  assert.equal(await amount(second), 4000);
  assert.equal(await amount(first), 0);
  await page.fill(field(second), '0');
  await page.fill(field(first), '4000');
  await suggest();
  assert.equal(await amount(third), 16000);
  assert.equal(await amount(second), 0);
  assert.equal(await amount(first), 4000);
  assert.match(await page.innerText('main'), /\$20000\.00 proposed,\s*\$0\.00 left unapplied/);
  if (process.env.BOOKS_SCREENSHOT_DIR) {
    const path = require('node:path').join(process.env.BOOKS_SCREENSHOT_DIR, 'payments360.png');
    await page.screenshot({path});
  }
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
  await confirm(page);
  await page.waitForURL(url => url.pathname === detail(receipt));
  assert.match(await page.innerText('main'), /Available: \$0\.00/);
  const invoiceRow = id => page.locator('tr').filter({has:page.locator('a[href="/invoices/' + id + '/detail/"]')});
  assert.match(await invoiceRow(first).innerText(), /\$4000\.00/);
  assert.match(await invoiceRow(third).innerText(), /\$16000\.00/);
  assert.equal(await invoiceRow(second).count(), 0);
  await tab.close();
  console.log('PASS: due order, no early application, concurrent receipt, override, skip, phone');
}

withBook(checkPayments, 'payments').catch(error => {console.error(error); process.exitCode = 1;});
