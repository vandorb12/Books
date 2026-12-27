// Local verification only. Requires Playwright, Chrome and the project venv.
// Run from the repository root. A disposable demo exits when stdin closes.
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const path = require('node:path');
const readline = require('node:readline');
const {chromium} = require('playwright');

const fixture = String.raw`
import sys, tempfile, threading
from pathlib import Path
from scripts import demo_books
from wsgiref.simple_server import make_server

def local_server(*args, **kwargs):
    server = make_server(*args, **kwargs)
    def finish():
        sys.stdin.read()
        server.shutdown()
    threading.Thread(target=finish, daemon=True).start()
    return server

demo_books.make_server = local_server
with tempfile.TemporaryDirectory(prefix="books-conflict-") as root:
    demo_books.demo(Path(root) / "book", False)
`;

async function run() {
  const python = process.platform === 'win32' ? '.venv/Scripts/python.exe' : '.venv/bin/python';
  const child = spawn(path.resolve(python), ['-u', '-c', fixture], {
    windowsHide: true, stdio: ['pipe', 'pipe', 'inherit']
  });
  const exited = new Promise((resolve, reject) => {
    child.once('error', reject);
    child.once('exit', resolve);
  });
  let browser;
  try {
    let url, username, password;
    for await (const line of readline.createInterface({input:child.stdout})) {
      if (line.startsWith('Review ')) url = line.slice(7);
      const match = line.match(/^User (\S+)\s+Temporary password (\S+)$/);
      if (match) {
        [, username, password] = match;
        break;
      }
    }
    assert.match(url, /^http:\/\/127\.0\.0\.1:\d+\/work\/\d+\/$/);
    assert(username && password);
    browser = await chromium.launch({channel:'chrome', headless:true});
    async function session(js) {
      const context = await browser.newContext({javaScriptEnabled:js});
      const pg = await context.newPage();
      pg.setDefaultTimeout(5000);
      await pg.goto(url);
      await pg.fill('#id_username',username);
      await pg.fill('#id_password',password);
      await pg.fill('#id_browser_label', js ? 'Office – Seattle' : 'Home laptop');
      if (js) await pg.check('#id_remember_label');
      await pg.click('button[type=submit]');
      await pg.goto(url);
      assert.equal(await pg.getAttribute('#week-hours-form','data-current-hours') * 1, 40);
      return pg;
    }
    const a = await session(true);
    const b = await session(false);
    const c = await a.context().newPage();
    await c.goto(url);
    for (const pg of [a,b]) {
      await pg.fill('#id_service_date','2026-05-12');
      await pg.fill('#id_category','Vacation');
      await pg.fill('#id_hours','-2');
      await pg.fill('#id_note',pg === a ? 'Saved by A' : 'Unsubmitted by B');
    }
    await a.click('#save-hours-only');
    assert.equal(Number(await a.getAttribute('#week-hours-form','data-current-hours')),38);
    await b.click('#save-hours-only');
    await c.click('#confirm-hours');
    for (const pg of [b,c]) {
      const body = await pg.innerText('body');
      assert.match(body,/38/);
      assert.match(body,/Saved by A/);
      assert.match(body,/Office – Seattle/);
      assert.match(body,/40.00/);
      assert.equal(await pg.locator('a[target="_blank"]').filter({hasText:'Review the saved week'}).count(),1);
      assert.match(body,/changed|stale|newer|another|out of date/i);
      if (pg === b) assert.match(body,/Unsubmitted by B/);
      await pg.goto(url);
      assert.equal(Number(await pg.getAttribute('#week-hours-form','data-current-hours')),38);
    }
    await b.click('#confirm-hours');
    await b.waitForSelector('#change-hours-heading');
    await b.fill('#correction-reason','Only one hour off');
    await b.click('button.caution-action');
    await b.fill('#id_service_date','2026-05-12');
    await b.fill('#id_category','Other');
    await b.fill('#id_hours','1');
    await b.click('#confirm-hours');
    await b.waitForSelector('#change-hours-heading');
    assert.match(await b.innerText('body'),/39\.00 hours/);
    const detail = await b.textContent('body');
    assert.match(detail, /Office – Seattle/);
    assert.match(detail, /Home laptop/);
    const page = await a.context().newPage();
    await page.goto(url);
    await page.locator('form[action*="logout"] button').first().click();
    await page.goto(new URL('/accounts/login/',url).href);
    assert.equal(await page.inputValue('#id_browser_label'),'Office – Seattle');
    console.log('PASS: two sessions, two tabs, JS off, stale adjustment and confirmation, 38 to 39 correction');
  } finally {
    child.stdin.end();
    if (browser) await browser.close();
    assert.equal(await exited,0);
  }
}
run().catch(error=>{console.error(error);process.exitCode=1;});
