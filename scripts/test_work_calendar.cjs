// Exercise saved work in a disposable local book at desktop and phone widths.
const assert = require('node:assert/strict');
const {withBook} = require('./test_weekend_billing.cjs');

async function checkCalendar({page, engagement, week}) {
  const url = '/work/calendar/?date=2026-04-01&client=1&engagement=' + engagement;
  const writes = [];
  page.on('request', r => { if (r.method() !== 'GET') writes.push(r.method()); });
  for (const width of [1320, 360]) {
    await page.setViewportSize({width, height:850});
    for (const view of ['month','week','day']) {
      const response = await page.goto(url + '&view=' + view);
      assert.equal(response.status(),200);
      const main = page.locator('main');
      assert.match(await main.innerText(), /Today/i);
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
      assert(overflow <= 1, view + ' overflows by ' + overflow + 'px at ' + width);
      if (process.env.BOOKS_SCREENSHOT_DIR) {
        const path = require('node:path').join(process.env.BOOKS_SCREENSHOT_DIR, view + width + '.png');
        await page.screenshot({path, fullPage:true});
      }
    }
    await page.locator('#week-help').focus();
    await page.keyboard.press('Enter');
    await page.locator('#week-panel[open]').waitFor();
    assert.match(await page.innerText('#week-panel'), /calendar/i);
    await page.keyboard.press('Escape');
    await page.locator('main a[href^="/work/' + week + '/"]').first().focus();
    await page.keyboard.press('Enter');
    await page.waitForURL('**/work/' + week + '/**');
    await page.locator('main a[href^="/work/calendar/"]').first().click();
    const selected = new URL(page.url()).searchParams;
    for (const [name, value] of Object.entries({date:'2026-04-01', view:'day', client:'1', engagement})) {
      assert.equal(selected.get(name), value, name);
    }
  }
  assert.deepEqual(writes, []);
  console.log('PASS: calendar, phone and desktop widths, help, keyboard and return filters');
}

withBook(checkCalendar).catch(error => {console.error(error); process.exitCode = 1;});
