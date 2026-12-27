// M11-001. Exercise the actual GET form, including its prefilled dates.
const assert = require('node:assert/strict');
const {withBook} = require('./test_weekend_billing.cjs');

async function checkScope({page}) {
  const range = 'start=2026-04-01&end=2026-04-30';
  const form = page.locator('#report-scope');
  const apply = form.getByRole('button', {name:'Apply scope'});
  const mode = value => form.locator('input[value="' + value + '"]').check();
  const params = () => Object.fromEntries(new URL(page.url()).searchParams);
  async function fits() {
    const excess = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    assert.ok(excess <= 1, page.url() + ' overflows by ' + excess + 'px');
  }
  for (const width of [1320, 360]) {
    await page.setViewportSize({width, height:850});
    await page.goto('/reports/');
    assert.match(await page.innerText('main'), /Showing this month through today/);
    await fits();
    await page.goto('/reports/receivables-aging/?' + range);
    await fits();
    await mode('as_of');
    assert.ok(await form.locator('#start').isDisabled());
    assert.ok(await form.locator('#end').isDisabled());
    await form.locator('#as_of').fill('2026-05-10');
    await mode('range');
    assert.equal(await form.locator('#start').inputValue(), '2026-04-01');
    await mode('as_of');
    await apply.click();
    assert.deepEqual(params(), {scope_mode:'as_of', as_of:'2026-05-10'});
    assert.match(await page.innerText('h1'), /May 10, 2026/);
    await mode('range');
    assert.ok(await form.locator('#as_of').isDisabled());
    await form.locator('#start').fill('2026-04-01');
    await form.locator('#end').fill('2026-04-30');
    await apply.click();
    assert.deepEqual(params(), {scope_mode:'range', start:'2026-04-01', end:'2026-04-30'});
    assert.match(await page.innerText('h1'), /April 30, 2026/);
    await page.goto('/reports/trial-balance/?' + range + '&as_of=2026-05-10');
    assert.match(await page.innerText('main'), /Your request was not applied/);
    await fits();
  }
  console.log('PASS: scope defaults, range and cutoff switches, refusal, desktop and phone');
}

withBook(checkScope).catch(error => {console.error(error); process.exitCode = 1;});
