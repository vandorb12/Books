// M11-005. The guided walkthrough rehearsal on the demo book's own synthetic
// book: keyboard and phone use, the captured April $4,000 and May 10 $3,850,
// cash and receivables kept apart, coverage notices with read-only next-step
// links and a safe return, the month-review read and the export preview over
// the same dates. The fixture mirrors scripts/demo_books.py (the same
// DatedAgingBookTests book, the same May 10 $150 application) plus one
// unreviewed June capture, so the walkthrough reads the figures the demo
// prints. Disposable synthetic book, headless Chrome, nothing posted.
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const {createInterface} = require('node:readline');
const {chromium} = require('playwright');

const fixture = String.raw`
import os, secrets, sys, tempfile, threading
from datetime import date
from pathlib import Path
from wsgiref.simple_server import make_server
with tempfile.TemporaryDirectory(prefix="books-walkthrough-") as root:
    os.environ.update(DJANGO_SETTINGS_MODULE="config.settings", DJANGO_DATA_DIR=root,
                      DJANGO_DEBUG="1", DJANGO_ALLOWED_HOSTS="127.0.0.1",
                      DJANGO_SECRET_KEY=secrets.token_urlsafe(48))
    import django
    django.setup()
    from django.core.management import call_command
    from django.core.wsgi import get_wsgi_application
    from django.db import connection
    from django.test import Client
    from core.expenses import capture_expense, new_capture_token
    from core.tests_m7_003 import DatedAgingBookTests
    assert Path(connection.settings_dict["NAME"]).resolve().parent == Path(root).resolve()
    call_command("migrate", verbosity=0)
    fixture = DatedAgingBookTests()
    fixture.client = Client()
    password = secrets.token_urlsafe(32)
    try:
        fixture.setUp()
        # The demo's own payment: received and applied on May 10, 2026.
        fixture.applied_payment(fixture.invoice, 15000, date(2026, 5, 10),
                                date(2026, 5, 10), "Synthetic May")
        # One unreviewed June capture: a real Needs-Review item the walkthrough
        # can open, outside the April window the demo reports Complete.
        june_capture, _ = capture_expense(
            new_capture_token(), date(2026, 6, 5), 4200,
            vendor="Synthetic June capture", business_purpose="Customer equipment",
            funding_account=fixture.bank)
        fixture.owner.set_password(password)
        fixture.owner.save()
    finally:
        fixture.doCleanups()  # release the fixture's pinned April clock
    with make_server("127.0.0.1", 0, get_wsgi_application()) as server:
        def stop():
            sys.stdin.read()
            server.shutdown()
        threading.Thread(target=stop, daemon=True).start()
        print(server.server_port, password, june_capture.pk, fixture.invoice.pk)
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
    assert(value, 'the walkthrough book did not start');
    const [port, password, capture] = value.split(' ');
    browser = await chromium.launch({channel: 'chrome', headless: true});
    const context = await browser.newContext({baseURL: 'http://127.0.0.1:' + port});
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.goto('/accounts/login/');
    await page.fill('#id_username', 'synthetic-owner');
    await page.fill('#id_password', password);
    await page.click('button[type=submit]');
    await check({page, capture});
    assert.deepEqual(errors, []);
  } finally {
    fixtureProcess.stdin.end();
    if (browser) await browser.close();
    assert.equal(await finished, 0);
  }
}

const localIso = d => [d.getFullYear(), String(d.getMonth() + 1).padStart(2, '0'),
                       String(d.getDate()).padStart(2, '0')].join('-');
const now = new Date();
const today = localIso(now);
const monthStart = localIso(new Date(now.getFullYear(), now.getMonth(), 1));
const APRIL = 'start=2026-04-01&end=2026-04-30';
const APRIL_MAY = 'start=2026-04-01&end=2026-05-31';
const APRIL_JUNE = 'start=2026-04-01&end=2026-06-30';
const MAY_JUNE = 'start=2026-05-01&end=2026-06-30';
const MAY_TEN = 'as_of=2026-05-10';
const TRIAL_JUNE = '/reports/trial-balance/?' + APRIL_JUNE;

async function checkWalkthrough({page, capture}) {
  const params = () => Object.fromEntries(new URL(page.url()).searchParams);
  async function fits() {
    const excess = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    assert.ok(excess <= 1, page.url() + ' overflows by ' + excess + 'px');
  }
  const form = page.locator('#report-scope');
  const mode = value => form.locator('input[value="' + value + '"]').check();
  const apply = form.getByRole('button', {name: 'Apply scope'});

  await page.setViewportSize({width: 1320, height: 900});

  // The Overview carries the same outstanding claim the reports will show.
  await page.goto('/');
  assert.match(await page.innerText('main'), /\$3,850\.00/);
  await fits();

  // Landing: the question cards, and a card opened with the keyboard only.
  await page.goto('/reports/');
  assert.match(await page.innerText('main'), /Showing this month through today/);
  for (const question of ['Who owes me money?', 'What came in and went out in cash?',
                          'Where did the money go?', 'Do the books balance?']) {
    assert.ok(await page.getByRole('link', {name: question}).first().isVisible(), question);
  }
  await fits();
  await page.getByRole('link', {name: 'Who owes me money?'}).first().press('Enter');
  assert.deepEqual(params(), {start: monthStart, end: today});
  assert.match(await page.innerText('h1'), /Receivables aging/);
  await fits();

  // April as a date range: the captured $4,000 claim, Complete for the window,
  // and the May 10 application named apart — "Applied later", never folded in.
  await mode('range');
  await form.locator('#start').fill('2026-04-01');
  await form.locator('#end').fill('2026-04-30');
  await apply.press('Enter');
  assert.match(await page.innerText('h1'), /April 30, 2026/);
  const agingText = await page.innerText('main');
  assert.match(agingText, /\$4000\.00/);
  assert.match(agingText, /No coverage gaps found for these dates/);
  assert.match(agingText, /dates outside this window are not judged here and are never shown as resolved/);
  assert.equal(await page.locator('#coverage-notices .badge').innerText(), 'Complete');
  assert.equal(await page.locator('td', {hasText: '$150.00 (1)'}).count(), 1);
  assert.equal(await page.locator('td', {hasText: '$0.00'}).count() >= 1, true);
  await fits();

  // Keyboard on the disclosure: Enter opens the detail, Enter closes it.
  const disclosure = page.locator('#coverage-notices details').first();
  await disclosure.locator('summary').focus();
  await page.keyboard.press('Enter');
  assert.equal(await disclosure.evaluate(el => el.open), true);
  assert.match(await disclosure.innerText(), /A Complete label is a coverage statement/);
  await page.keyboard.press('Enter');
  assert.equal(await disclosure.evaluate(el => el.open), false);

  // May 10 as a cutoff date: the claim is $3,850 there, partially paid, and
  // the carried-in statement stays visible.
  await mode('as_of');
  await form.locator('#as_of').fill('2026-05-10');
  await apply.press('Enter');
  assert.deepEqual(params(), {scope_mode: 'as_of', as_of: '2026-05-10'});
  assert.match(await page.innerText('h1'), /May 10, 2026/);
  const cutoffText = await page.innerText('main');
  assert.match(cutoffText, /\$3850\.00/);
  assert.match(cutoffText, /partially paid/i);
  // The carried-in statement lives on the ledger cutoff page, where the
  // opening-history section renders.
  await page.goto('/reports/trial-balance/?scope_mode=as_of&as_of=2026-05-10');
  assert.match(await page.innerText('main'),
               /A verified opening checkpoint is still only a balance anchor on its own closing date/);
  await fits();

  // Cash and receivables are the same book read two ways, never merged.
  await page.goto('/reports/profit-and-loss/?' + APRIL);
  const aprilSummary = await page.locator('.card table').first().innerText();
  assert.match(aprilSummary, /\$250\.00/);   // the only April cash receipt
  assert.match(aprilSummary, /\$310\.00/);   // April cash expenses
  assert.match(aprilSummary, /\$-60\.00/);   // net result
  assert.ok(!aprilSummary.includes('4000'), 'the unpaid claim is not cash income');
  await fits();
  await page.goto('/reports/profit-and-loss/?' + APRIL_MAY);
  const maySummary = await page.locator('.card table').first().innerText();
  assert.match(maySummary, /\$250\.00/);    // the May 10 $150 changed the claim, not the cash figures
  assert.match(maySummary, /\$320\.00/);
  assert.ok(!maySummary.includes('400'), 'the applied money is not double-counted as income');
  await fits();

  // Widening to April–June: Partial, notices that name account and next step,
  // the carried-in judgment, and the mechanism stated outright.
  await page.goto(TRIAL_JUNE);
  const wideText = await page.innerText('main');
  assert.equal(await page.locator('#coverage-notices .badge').innerText(), 'Partial');
  assert.match(wideText, /A wider date range can show more issues/);
  // The opening-history anchor statement stays plain on the page (the carried-in
  // read belongs to the ledger reports, where this section renders).
  assert.match(wideText, /A verified opening checkpoint is still only a balance anchor/);
  assert.match(wideText, /carried-in history is not yet reviewed/);
  assert.match(wideText, /no posted history reaches earlier than the selected window/);
  assert.match(wideText, /\$1050\.00/);
  await fits();

  // A next-step link opens the expense queue filtered to the named capture,
  // changes nothing, and the keyboard-activated return restores the report
  // with its dates unchanged.
  const expenseLink = page.locator('#coverage-notices [data-notice-kind="unreviewed_expense_captures"] a',
                                   {hasText: /Open the 1 expense capture\(s\) needing review/});
  assert.equal(await expenseLink.count(), 1);
  await expenseLink.click();
  await page.waitForURL(/\/expenses\/\?capture_ids=/);
  assert.match(page.url(), new RegExp('capture_ids(?:=|%3D)' + capture + '(?:,|$|&)'));
  const queueText = await page.innerText('main');
  assert.match(queueText, /Showing only the expense captures named by the report notice/);
  assert.match(queueText, /Synthetic June capture/);
  assert.match(queueText, /Opening this filtered view changed nothing/);
  await fits();
  await page.getByRole('link', {name: 'Return to the report with its dates unchanged'}).press('Enter');
  await page.waitForURL(url => url.pathname === '/reports/trial-balance/' &&
                               url.search === '?' + APRIL_JUNE);
  assert.match(await page.innerText('main'), /\$1050\.00/);

  // A gap notice opens the account's reconcile page with the dates prefilled,
  // the statement balance still blank, and the same safe return.
  const reconcileLink = page.locator('[data-notice-kind] a',
                                     {hasText: 'Open the reconcile page for these dates'}).first();
  assert.ok(await reconcileLink.isVisible());
  await reconcileLink.click();
  await page.waitForURL(/\/accounts\/financial\/\d+\/reconcile\//);
  assert.match(await page.inputValue('#id_period_start'), /^2026-06-\d\d$/);
  assert.match(await page.inputValue('#id_period_end'), /^2026-06-\d\d$/);
  assert.equal(await page.inputValue('#id_statement_balance'), '');
  const reconcileText = await page.innerText('main');
  assert.match(reconcileText, /Opening this link reconciled, posted and changed nothing/);
  assert.match(reconcileText, /statement balance is never prefilled/);
  await fits();
  await page.getByRole('link', {name: 'Return to the report with its dates unchanged'}).click();
  await page.waitForURL(url => url.pathname === '/reports/trial-balance/' &&
                               url.search === '?' + APRIL_JUNE);
  assert.equal(await page.locator('#coverage-notices .badge').innerText(), 'Partial');

  // A window that starts after the book's earliest event names the dates
  // before it instead of hiding them.
  await page.goto('/reports/trial-balance/?' + MAY_JUNE);
  const carriedText = await page.innerText('main');
  assert.match(carriedText, /These dates begin before the selected window/);
  assert.match(carriedText, /They are never shown as resolved/);
  await fits();

  // The month review read: nothing blocks April, the unpaid invoice and the
  // unbilled week are disclosed follow-ups, and the state is plainly stated.
  await page.goto('/reports/months/2026-04-01/');
  const monthText = await page.innerText('main');
  assert.match(monthText, /Review state:/);
  assert.match(monthText, /Not reviewed/);
  assert.match(monthText, /Nothing in this month would block a close review/);
  assert.match(monthText, /unpaid_invoices/);
  assert.match(monthText, /\$4000\.00/);
  assert.match(monthText, /records your decision only/);
  await fits();

  // The export preview over the same dates reports the same coverage judgment
  // and the same control totals — as a range and as a cutoff.
  await page.goto('/export/archive/?' + APRIL_JUNE);
  const exportText = await page.innerText('main');
  assert.match(exportText, /Partial/);
  assert.match(exportText, /A coverage label never changes an exported amount/);
  // The export preview names the same control totals the April–June trial
  // balance reports — the very figures the walkthrough just read (the exact
  // cent-level match is proved by the Python parity tests).
  const exportTotals = await page.locator('table').first().innerText();
  for (const amount of exportTotals.match(/\$[\d,]+\.\d\d/g) || []) {
    assert.ok(wideText.includes(amount), `export total ${amount} missing from the trial balance`);
  }
  assert.equal(await page.getByRole('cell', {name: 'NO', exact: true}).count(), 0);
  await fits();
  await page.goto('/export/archive/?' + MAY_TEN);
  assert.match(await page.innerText('main'),
               /as of 2026-05-10 \(balances through this date\)/);
  await fits();
  await page.goto('/export/archive/?' + APRIL_MAY);
  assert.equal(await page.locator('.badge').filter({hasText: 'Complete'}).count() >= 1, true);
  assert.match(await page.innerText('main'), /2026-04-01 through 2026-05-31 inclusive/);
  await fits();

  // The phone pass: the same guided read at 360px, nothing overflowing.
  await page.setViewportSize({width: 360, height: 850});
  for (const path of ['/reports/', '/reports/receivables-aging/?' + APRIL,
                     '/reports/receivables-aging/?' + MAY_TEN,
                     '/reports/profit-and-loss/?' + APRIL, TRIAL_JUNE,
                     '/expenses/?capture_ids=' + capture + '&return_to=' + encodeURIComponent(TRIAL_JUNE),
                     '/reports/months/2026-04-01/', '/export/archive/?' + APRIL_MAY]) {
    await page.goto(path);
    await fits();
  }
  // The complete-window boundary sentence survives the phone width too.
  await page.goto('/reports/receivables-aging/?' + APRIL);
  assert.match(await page.innerText('main'),
               /dates outside this window are not judged here and are never shown as resolved/);
  await fits();
}

withBook(checkWalkthrough)
  .then(() => console.log('PASS: walkthrough rehearsal — keyboard, phone, $4,000 and $3,850, ' +
                          'cash and receivables apart, notices, filtered review and safe return, ' +
                          'month read, export parity.'))
  .catch(error => {console.error(error); process.exitCode = 1;});
