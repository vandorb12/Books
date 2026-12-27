// The disposable book contains one 43-hour week crossing March/April
// plus two unconfirmed April weeks. Neither proposal is billable.
const assert = require('node:assert/strict');
const {withBook} = require('./test_weekend_billing.cjs');

async function checkMonth({page, engagement}) {
  const writes = [];
  page.on('request', request => {
    if (request.method() !== 'GET') writes.push(request.method());
  });
  for (const width of [1320,360]) {
    await page.setViewportSize({width, height:850});
    for (const [date, worked, billed] of [['2026-03-15',16,0], ['2026-04-15',27,43]]) {
      await page.goto('/work/calendar/?view=month&date=' + date +
        '&client=1&engagement=' + engagement + '&mode=worked');
      for (const [mode, hours] of [['worked',worked], ['billing',billed]]) {
        const link = page.locator('.cal-mode a[href*="mode=' + mode + '"]');
        if (mode === 'billing') {
          await link.focus();
          await page.keyboard.press('Enter');
          await page.waitForURL(url => url.searchParams.get('mode') === mode);
        }
        assert.equal(await link.getAttribute('aria-current'), 'true');
        const params = new URL(page.url()).searchParams;
        assert.equal(params.get('date'), date);
        assert.equal(params.get('client'), '1');
        assert.equal(params.get('engagement'), engagement);
        assert.equal(await page.innerText('.cal-primary'), hours.toFixed(2) + ' h');
        assert.equal(await page.innerText('.cal-card-total'), hours.toFixed(2) + ' h');
        assert.match(await page.innerText('.cal-cross'), /16 h worked in March/);
        assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
        if (process.env.BOOKS_SCREENSHOT_DIR && worked === 27) {
          const path = require('node:path').join(process.env.BOOKS_SCREENSHOT_DIR, mode + width + '.png');
          await page.screenshot({path});
        }
      }
    }
  }
  assert.deepEqual(writes, []);
  console.log('PASS: March 16/0, April 27/43, mode, filters, keyboard, phone, read-only');
}

withBook(checkMonth, 'month').catch(error => {console.error(error); process.exitCode = 1;});
