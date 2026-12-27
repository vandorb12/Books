// M11-002. Question-first landing, derived scope shortcuts, date retention,
// keyboard activation and phone width, on the disposable synthetic book.
const assert = require('node:assert/strict');
const {withBook} = require('./test_weekend_billing.cjs');

const localIso = d => [d.getFullYear(), String(d.getMonth() + 1).padStart(2, '0'),
                       String(d.getDate()).padStart(2, '0')].join('-');
const monthName = d => d.toLocaleString('en-US', {month: 'long'});
const re = s => new RegExp(s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
const now = new Date();
const today = localIso(now);
const monthStart = localIso(new Date(now.getFullYear(), now.getMonth(), 1));
const lastStart = new Date(now.getFullYear(), now.getMonth() - 1, 1);
const lastEnd = new Date(now.getFullYear(), now.getMonth(), 0);
const thisMonthReadable = now.getDate() === 1
  ? `${monthName(now)} 1, ${now.getFullYear()}`
  : `${monthName(now)} 1\u2013${now.getDate()}, ${now.getFullYear()}`;
const lastMonthReadable =
  `${monthName(lastStart)} 1\u2013${lastEnd.getDate()}, ${lastEnd.getFullYear()}`;

const CARDS = {
  'Who owes me money?': '/reports/receivables-aging/',
  'What came in and went out in cash?': '/reports/profit-and-loss/',
  'Where did the money go?': '/reports/expenses/',
  'Do the books balance?': '/reports/trial-balance/',
};
const SPECIALISTS = {
  'Financial position': '/reports/financial-position/',
  'Cash movement': '/reports/cash-movement/',
  'Client income detail': '/reports/clients/',
  'Reimbursements': '/reports/reimbursements/',
  'Close exceptions': '/reports/close-exceptions/',
  'Preparer packet': '/reports/preparer-packet/',
  'Month reviews': '/reports/months/',
};

async function checkLanding({page}) {
  const params = () => Object.fromEntries(new URL(page.url()).searchParams);
  async function fits() {
    const excess = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    assert.ok(excess <= 1, page.url() + ' overflows by ' + excess + 'px');
  }
  const nav = () => page.locator('nav[aria-label="Report date shortcuts"]');
  const shortcutHref = async name =>
    await nav().getByRole('link', {name}).first().getAttribute('href');

  for (const width of [1320, 360]) {
    await page.setViewportSize({width, height: 850});

    // Default landing: derived shortcuts and cards carrying this month through today.
    await page.goto('/reports/');
    assert.equal(await shortcutHref('This month through today'),
                 '/reports/?start=' + monthStart + '&end=' + today);
    assert.equal(await shortcutHref(/Last completed month/),
                 '/reports/?start=' + localIso(lastStart) + '&end=' + localIso(lastEnd));
    assert.match(await shortcutHref(/All activity/),
                 /^\/reports\/\?start=\d{4}-\d{2}-\d{2}&end=\d{4}-\d{2}-\d{2}$/);
    assert.match(await page.innerText('main'), /nothing posted yet/);
    assert.match(await nav().getByRole('link', {name: /All activity/}).innerText(), /Custom dates|nothing posted yet/);
    assert.ok(await nav().getByRole('link', {name: 'Custom dates'}).getAttribute('href'), '#report-scope');
    for (const [question, path] of Object.entries(CARDS)) {
      assert.equal(await page.getByRole('link', {name: question}).first().getAttribute('href'),
                   path + '?start=' + monthStart + '&end=' + today, question);
    }
    await fits();

    // Keyboard: a card link activated with Enter opens the carried scope.
    await page.getByRole('link', {name: 'Do the books balance?'}).first().press('Enter');
    assert.deepEqual(params(), {start: monthStart, end: today});
    assert.match(await page.innerText('main'), re(thisMonthReadable));
    await fits();

    // Keyboard: the last-completed-month shortcut opens its own named window.
    await page.goto('/reports/');
    await nav().getByRole('link', {name: /Last completed month/}).first().press('Enter');
    assert.deepEqual(params(), {start: localIso(lastStart), end: localIso(lastEnd)});
    assert.match(await page.innerText('main'), re(lastMonthReadable));
    assert.equal(await nav().getByRole('link', {name: /Last completed month/}).getAttribute('aria-current'), 'true');
    await fits();

    // Custom range: the aging card drilldown and its return both keep the dates.
    await page.goto('/reports/?start=2026-04-01&end=2026-04-30');
    assert.match(await page.innerText('main'), /April 1\u201330, 2026/);
    await page.getByRole('link', {name: 'Who owes me money?'}).first().click();
    assert.deepEqual(params(), {start: '2026-04-01', end: '2026-04-30'});
    assert.match(await page.innerText('main'), /April 1\u201330, 2026/);
    await page.getByRole('link', {name: 'Back to Reports'}).first().click();
    assert.deepEqual(params(), {start: '2026-04-01', end: '2026-04-30'});

    // Cutoff: the cards carry as_of and the aging page reads the same balance date.
    await page.goto('/reports/?as_of=2026-04-30');
    assert.equal(await page.getByRole('link', {name: 'Who owes me money?'}).first().getAttribute('href'),
                 '/reports/receivables-aging/?as_of=2026-04-30');
    await page.getByRole('link', {name: 'Who owes me money?'}).first().click();
    assert.deepEqual(params(), {as_of: '2026-04-30'});
    assert.match(await page.innerText('h1'), /April 30, 2026/);

    // Header: the Reports link on a report page keeps the cutoff being read.
    const headerReports = page.locator('nav[aria-label="Main"]')
      .getByRole('link', {name: 'Reports', exact: true});
    assert.equal(await headerReports.getAttribute('href'), '/reports/?as_of=2026-04-30');
    await headerReports.click();
    assert.deepEqual(params(), {as_of: '2026-04-30'});
    assert.match(await page.innerText('main'), /April 30, 2026/);

    // Specialists stay discoverable, carry the range, and the month index returns with it.
    await page.goto('/reports/?start=2026-04-01&end=2026-04-30');
    for (const [name, path] of Object.entries(SPECIALISTS)) {
      assert.equal(await page.getByRole('link', {name, exact: true}).first().getAttribute('href'),
                   path + '?start=2026-04-01&end=2026-04-30', name);
    }
    await page.getByRole('link', {name: 'Month reviews', exact: true}).first().click();
    assert.deepEqual(params(), {start: '2026-04-01', end: '2026-04-30'});
    const back = page.locator('main').getByRole('link', {name: 'Reports', exact: true});
    assert.equal(await back.getAttribute('href'), '/reports/?start=2026-04-01&end=2026-04-30');
    await back.click();
    assert.deepEqual(params(), {start: '2026-04-01', end: '2026-04-30'});
    await fits();

    // A non-report page keeps the plain header link: no invented scope.
    await page.goto('/');
    assert.equal(await page.locator('nav[aria-label="Main"]')
      .getByRole('link', {name: 'Reports', exact: true}).getAttribute('href'), '/reports/');
  }
  console.log('PASS: landing cards, derived shortcuts, keyboard, cutoff and range retention, desktop and phone.');
}

withBook(checkLanding).catch(error => {console.error(error); process.exitCode = 1;});
