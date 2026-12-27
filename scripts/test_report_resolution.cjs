// M11-004. Resolution links from coverage notices to the existing review
// screens, filtered to the notice's own identities, with a safe return to the
// same report dates. Disposable synthetic book only, headless Chrome.
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const {createInterface} = require('node:readline');
const {chromium} = require('playwright');

const fixture = String.raw`
import os, secrets, sys, tempfile, threading
from datetime import date
from pathlib import Path
from wsgiref.simple_server import make_server
with tempfile.TemporaryDirectory(prefix="books-resolution-") as root:
    os.environ.update(DJANGO_SETTINGS_MODULE="config.settings", DJANGO_DATA_DIR=root,
                      DJANGO_DEBUG="1", DJANGO_ALLOWED_HOSTS="127.0.0.1",
                      DJANGO_SECRET_KEY=secrets.token_urlsafe(48))
    import django
    django.setup()
    from django.core.management import call_command
    from django.core.wsgi import get_wsgi_application
    from django.db import connection
    from django.contrib.auth.models import User
    from django.utils import timezone
    from core.tests_m2_001 import _make_base
    from core.models import FinancialAccount, LegacyInvoice
    from core.expenses import capture_expense, new_capture_token
    assert Path(connection.settings_dict["NAME"]).resolve().parent == Path(root).resolve()
    call_command("migrate", verbosity=0)
    password = secrets.token_urlsafe(32)
    User.objects.create_user("tester", password=password)
    _, client, _, _ = _make_base()
    account = FinancialAccount.objects.create(
        name="Synthetic checking", account_type="bank", ownership="business",
        currency="USD")
    named_capture, _ = capture_expense(
        new_capture_token(), date(2026, 4, 10), 4200,
        vendor="Synthetic pending supplier", business_purpose="Customer equipment",
        funding_account=account)
    other_capture, _ = capture_expense(
        new_capture_token(), date(2026, 5, 12), 900,
        vendor="Synthetic unrelated capture", business_purpose="Office supplies",
        funding_account=account)
    named_legacy = LegacyInvoice.objects.create(
        client=client, original_id="LEG-M11-004-A",
        evidence_source="Synthetic prior archive")
    other_legacy = LegacyInvoice.objects.create(
        client=client, original_id="LEG-M11-004-B",
        evidence_source="Synthetic prior archive",
        reviewed_at=timezone.now(), reviewer="owner",
        payment_history_unknown=False)
    with make_server("127.0.0.1", 0, get_wsgi_application()) as server:
        def stop():
            sys.stdin.read()
            server.shutdown()
        threading.Thread(target=stop, daemon=True).start()
        print(server.server_port, password, account.pk, named_capture.pk,
              other_capture.pk, named_legacy.pk, other_legacy.pk)
        server.serve_forever()
    connection.close()
`;

async function withBook(check) {
  const python = process.platform === 'win32' ? '.venv/Scripts/python.exe' : '.venv/bin/python';
  const fixtureProcess = spawn(python, ['-u', '-c', fixture], {
    windowsHide: true, stdio: ['pipe', 'pipe', 'inherit'],
  });
  const finished = new Promise(resolve => fixtureProcess.on('exit', resolve));
  let browser;
  try {
    const lines = createInterface({input: fixtureProcess.stdout});
    const {value} = await lines[Symbol.asyncIterator]().next();
    assert(value);
    const [port, password, account, capture, otherCapture, legacy, otherLegacy] = value.split(' ');
    browser = await chromium.launch({channel: 'chrome', headless: true});
    const context = await browser.newContext({baseURL: 'http://127.0.0.1:' + port});
    const page = await context.newPage();
    page.setDefaultTimeout(6000);
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.goto('/accounts/login/');
    await page.fill('#id_username', 'tester');
    await page.fill('#id_password', password);
    await page.click('button[type=submit]');
    await check({page, account, capture, otherCapture, legacy, otherLegacy});
    assert.deepEqual(errors, []);
  } finally {
    fixtureProcess.stdin.end();
    if (browser) await browser.close();
    assert.equal(await finished, 0);
  }
}

const reportPath = '/reports/trial-balance/?start=2026-04-01&end=2026-04-30';

async function checkResolution({page, account, capture, otherCapture, legacy, otherLegacy}) {
  await page.setViewportSize({width: 1320, height: 1000});

  // Statement example: the gap notice opens the existing reconcile screen
  // with the period dates prefilled, the statement balance still blank, a
  // plain return link, and no change to the warning on return.
  await page.goto(reportPath);
  const reconcileLink = page.locator(
    '[data-notice-kind="no_reviewed_coverage"] a',
    {hasText: 'Open the reconcile page for these dates'});
  assert.equal(await reconcileLink.count(), 1);
  const statementHref = await reconcileLink.getAttribute('href');
  assert.ok(statementHref.startsWith('/accounts/financial/' + account + '/reconcile/'));
  await reconcileLink.click();
  await page.waitForURL(/\/accounts\/financial\/\d+\/reconcile\//);
  assert.equal(await page.inputValue('#id_period_start'), '2026-04-01');
  assert.equal(await page.inputValue('#id_period_end'), '2026-04-30');
  assert.equal(await page.inputValue('#id_statement_balance'), '');
  const reconcileText = await page.innerText('main');
  assert.match(reconcileText, /Opening this link reconciled, posted and changed nothing/);
  assert.match(reconcileText, /Return to the report with its dates unchanged/);
  assert.match(reconcileText, /statement balance is never prefilled/);
  await page.getByRole('link', {name: 'Return to the report with its dates unchanged'}).click();
  await page.waitForURL(url => url.pathname === '/reports/trial-balance/' &&
                               url.search === '?start=2026-04-01&end=2026-04-30');
  assert.equal(await page.locator('[data-notice-kind="no_reviewed_coverage"]').count(), 1);

  // Secondary coverage link prefills its range and keeps the same return.
  await page.goto(reportPath);
  const coverageLink = page.locator(
    '[data-notice-kind="no_reviewed_coverage"] a',
    {hasText: "See this account's coverage evidence"});
  await coverageLink.click();
  await page.waitForURL(/\/accounts\/financial\/\d+\/coverage\//);
  assert.equal(await page.inputValue('#id_range_start'), '2026-04-01');
  assert.equal(await page.inputValue('#id_range_end'), '2026-04-30');
  assert.match(await page.innerText('main'), /dates below were prefilled from the report link/);
  assert.match(await page.innerText('main'), /Return to the report with its dates unchanged/);
  await page.getByRole('link', {name: 'Return to the report with its dates unchanged'}).click();
  await page.waitForURL(url => url.pathname === '/reports/trial-balance/' &&
                               url.search === '?start=2026-04-01&end=2026-04-30');

  // Expense example: the unreviewed-capture notice opens the existing queue
  // filtered to the named capture, not the whole queue, and returns intact.
  await page.goto(reportPath);
  const expenseLink = page.locator(
    '[data-notice-kind="unreviewed_expense_captures"] a',
    {hasText: /Open the \d+ expense capture\(s\) needing review/});
  assert.equal(await expenseLink.count(), 1);
  await expenseLink.click();
  await page.waitForURL(/\/expenses\/\?capture_ids=/);
  assert.match(page.url(), new RegExp('capture_ids(?:=|%3D)' + capture + '(?:,|$|&)'));
  const expenseText = await page.innerText('main');
  assert.match(expenseText, /Showing only the expense captures named by the report notice/);
  assert.match(expenseText, /Synthetic pending supplier/);
  assert.ok(!expenseText.includes('Synthetic unrelated capture'),
            'the filtered queue must not show unrelated captures');
  assert.match(expenseText, /Opening this filtered view changed nothing/);
  await page.getByRole('link', {name: 'Return to the report with its dates unchanged'}).click();
  await page.waitForURL(url => url.pathname === '/reports/trial-balance/' &&
                               url.search === '?start=2026-04-01&end=2026-04-30');
  assert.equal(await page.locator('[data-notice-kind="unreviewed_expense_captures"]').count(), 1);

  // Stale expense filter: explicit empty/missing state, never the whole queue.
  const staleCapture = Number(otherCapture) + 999999;
  await page.goto('/expenses/?capture_ids=' + staleCapture +
                  '&return_to=' + encodeURIComponent(reportPath));
  const staleText = await page.innerText('main');
  assert.match(staleText, /no longer|not recorded now/i);
  assert.match(staleText, /No matching expense capture is recorded now/);
  assert.match(staleText, /No expense capture named by the report notice is present/);
  assert.ok(!staleText.includes('Synthetic pending supplier'));
  assert.match(staleText, /Return to the report with its dates unchanged/);

  // Unsafe return values are dropped rather than rendered as a link.
  await page.goto('/expenses/?capture_ids=' + capture +
                  '&return_to=' + encodeURIComponent('https://example.invalid/reports/x'));
  const unsafeText = await page.innerText('main');
  assert.ok(!unsafeText.includes('example.invalid'));
  assert.ok(!unsafeText.includes('Return to the report with its dates unchanged'));
  assert.match(unsafeText, /Synthetic pending supplier/);

  // Legacy example: the archive is filtered to the named invoice.
  await page.goto(reportPath);
  const legacyLink = page.locator(
    '[data-notice-kind="legacy_outside_statement_coverage"] a',
    {hasText: /Open the \d+ legacy invoice\(s\) needing review/});
  assert.equal(await legacyLink.count(), 1);
  await legacyLink.click();
  await page.waitForURL(/\/legacy\/\?invoice_ids=/);
  const legacyText = await page.innerText('main');
  assert.match(legacyText, /LEG-M11-004-A/);
  assert.ok(!legacyText.includes('LEG-M11-004-B'),
            'the filtered archive must not show an unnamed invoice');
  assert.match(legacyText, /Opening this filtered view changed nothing/);
  await page.getByRole('link', {name: 'Return to the report with its dates unchanged'}).click();
  await page.waitForURL(url => url.pathname === '/reports/trial-balance/' &&
                               url.search === '?start=2026-04-01&end=2026-04-30');

  // The phone width does not overflow on a notice with a resolution link.
  await page.setViewportSize({width: 360, height: 850});
  await page.goto(reportPath);
  const excess = await page.evaluate(() =>
    document.documentElement.scrollWidth - innerWidth);
  assert.ok(excess <= 1, 'phone width overflows by ' + excess + 'px');
}

withBook(checkResolution)
  .then(() => console.log('PASS: resolution links, filtered review screens, safe return, stale and unsafe targets.'))
  .catch(error => {console.error(error); process.exitCode = 1;});
