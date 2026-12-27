// M10-006 browser acceptance on the disposable weekend fixture.
const assert = require('node:assert/strict');
const {withBook} = require('./test_weekend_billing.cjs');

async function checkDaily({page, pending, following}) {
  const detail = '/work/' + pending + '/';
  for (const width of [1320, 360]) {
    await page.setViewportSize({width, height:850});
    await page.goto(detail);
    await page.locator('a[href="' + detail + 'daily/"]').focus();
    await page.keyboard.press('Enter');
    await page.waitForURL('**/daily/');
    assert.equal(await page.innerText('#entered-total'), '40.00');
    if (process.env.BOOKS_SCREENSHOT_DIR) {
      const path = require('node:path').join(process.env.BOOKS_SCREENSHOT_DIR, 'daily' + width + '.png');
      await page.screenshot({path});
    }
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
    await page.locator('#week-help').focus();
    await page.keyboard.press('Enter');
    await page.locator('#week-panel[open]').waitFor();
    assert.match(await page.innerText('#week-panel'), /weekday/i);
    await page.keyboard.press('Escape');
    await page.fill('#id_hours_4','0');
    await page.getByRole('link',{name:/Cancel/}).click();
    await page.waitForURL('**' + detail);
  }
  await page.goto(detail + 'daily/');
  assert.equal(await page.innerText('#entered-total'), '40.00');
  await page.fill('#id_hours_4','');
  await page.click('button[value=confirm]');
  await page.getByText(/A blank day is not a zero/).first().waitFor();
  await page.fill('#id_hours_4','0');
  await page.fill('#id_category_4','Vacation');
  await page.fill('#id_hours_5','4');
  await page.fill('#id_category_5','Extra work');
  assert.equal(await page.innerText('#entered-total'), '36.00');
  await page.click('button[value=save]');
  await page.waitForURL('**/daily/');
  assert.equal(await page.innerText('#entered-total'), '36.00');
  await page.click('button[value=confirm]');
  await page.waitForURL('**' + detail);
  assert.match(await page.innerText('body'), /confirmed at 36/);
  await page.goto('/work/' + following + '/');
  await page.locator('#confirm-hours').waitFor();
  assert.match(await page.innerText('main'), /40\.00/);
  console.log('PASS: daily hours, mobile, keyboard, help, cancel, blank, 36 hours, next 40');
}

withBook(checkDaily).catch(error => {console.error(error); process.exitCode = 1;});
