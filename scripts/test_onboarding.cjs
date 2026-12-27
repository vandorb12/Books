// Chrome walkthrough of a disposable, loopback-only book. Run from the repo root.
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const {createInterface} = require('node:readline');
const {chromium} = require('playwright');

const fixture = String.raw`
import os, secrets, sys, tempfile, threading
import hashlib
from contextlib import ExitStack
from pathlib import Path
from wsgiref.simple_server import make_server
with tempfile.TemporaryDirectory(prefix="books-onboarding-") as workspace, ExitStack() as stack:
    root = Path(workspace) / "book"
    root.mkdir()
    os.environ.update(DJANGO_SETTINGS_MODULE="config.settings", DJANGO_DATA_DIR=str(root),
                      DJANGO_DEBUG="1", DJANGO_ALLOWED_HOSTS="127.0.0.1",
                      DJANGO_SECRET_KEY=secrets.token_urlsafe(48))
    import django
    django.setup()
    from django.core.management import call_command
    from django.core.wsgi import get_wsgi_application
    from django.db import connection
    assert Path(connection.settings_dict["NAME"]).resolve().parent == Path(root).resolve()
    call_command("migrate", verbosity=0)
    if sys.argv[1] == "month":
        # Keep the synthetic PDF in the same month as the payment and statements.
        import datetime
        from core.tests_clock import pinned_book_clock
        stack.enter_context(pinned_book_clock(datetime.date(2026, 12, 23),
                                              datetime.datetime(2026, 12, 23, 9)))
    password = secrets.token_urlsafe(32)
    from django.conf import settings
    settings.ROOT_URLCONF='config.native_urls'
    settings.BOOKS_PAIRING_HASH=hashlib.sha256(password.encode()).hexdigest()
    settings.BOOKS_SERVE_MODE='proxy'
    with make_server("127.0.0.1", 0, get_wsgi_application()) as server:
        def stop():
            sys.stdin.read()
            server.shutdown()
        threading.Thread(target=stop, daemon=True).start()
        print(server.server_port,password)
        server.serve_forever()
    from core.models import Business, Client, Engagement, WorkWeek, Invoice, JournalEntry, FinancialAccount, BookSetup
    from django.contrib.auth import get_user_model
    if sys.argv[1] == "month":
        from core.models import StatementReconciliation
        from core.finalize import get_pdf_bytes
        try:
            assert BookSetup.objects.get().stage == BookSetup.STAGE_COMPLETED
            assert Invoice.objects.count() == 1 and len(get_pdf_bytes(Invoice.objects.get())[0]) > 500
            periods = list(StatementReconciliation.objects.values_list("status",flat=True))
            assert periods == ["reconciled","reconciled"], periods
            # Two openings, income, expense, reversal, replacement and transfer.
            assert JournalEntry.objects.count() == 7, JournalEntry.objects.count()
            for entry in JournalEntry.objects.all():
                lines = list(entry.lines.values_list("direction", "amount_cents"))
                assert sum(n if d == "debit" else -n for d,n in lines) == 0, lines
        finally:
            connection.close()
        sys.exit(0)
    if sys.argv[1] in ("new","switch","billing_now"):
        assert get_user_model().objects.count()==Business.objects.count()==1
        assert BookSetup.objects.get().stage == BookSetup.STAGE_COMPLETED
        assert not Invoice.objects.exists() and not JournalEntry.objects.exists()
        expected = int(sys.argv[1]=="billing_now")
        for model in (Client,Engagement,WorkWeek,FinancialAccount):
            assert model.objects.count()==expected, model.__name__
        if expected:
            assert WorkWeek.objects.get().status == "needs_confirmation"
    import subprocess, shutil, datetime as dt
    from scripts.snapshot_books import snapshot
    digest = ""
    if expected:
        from core.workweeks import confirm_week
        from core.invoices import create_draft, add_allocation
        from core.finalize import finalize_invoice, get_pdf_bytes
        week = WorkWeek.objects.get()
        confirm_week(week, "owner")
        week.refresh_from_db()
        draft = create_draft(Client.objects.get())
        add_allocation(draft, week)
        issued = finalize_invoice(draft, dt.date.today() + dt.timedelta(days=30))
        digest = hashlib.sha256(get_pdf_bytes(issued)[0]).hexdigest()
    connection.close()
    copy = Path(workspace) / "snapshot"
    snapshot(root, copy)
    root.rename(Path(workspace) / "offline")
    shutil.copytree(copy, root)
    subprocess.run([sys.executable, "-c", """
import django, sys, hashlib
django.setup()
from django.contrib.auth import get_user_model
from django.test import Client
from django.test.utils import setup_test_environment
from django.urls import reverse
from core.models import BookSetup, Invoice, LegacyInvoice, WorkWeek, JournalEntry
from core.invoices import get_selectable_weeks
from core.finalize import get_pdf_bytes
setup_test_environment()
assert BookSetup.objects.get().stage == BookSetup.STAGE_COMPLETED
browser = Client(HTTP_HOST="127.0.0.1")
browser.force_login(get_user_model().objects.get())
home = browser.get("/")
assert home.status_code == 200 and b"backup-reminder" in home.content
assert (b"migration-reminder" in home.content) == (sys.argv[1] != "new")
report = browser.get("/reports/trial-balance/")
assert report.status_code == 200
assert (b"No account statements to check" in report.content) == (sys.argv[1] != "billing_now")
if sys.argv[1] == "billing_now":
    assert reverse("legacy_list").encode() in home.content
    assert browser.get(reverse("historical_backfill_queue")).status_code == 200
    coverage = report.context["report"]["coverage"]["status_label"]
    assert coverage == "Partial", coverage
    invoice = Invoice.objects.get()
    week = WorkWeek.objects.get()
    browser.post(reverse("legacy_create"), {
        "client":invoice.client_id, "original_id":"prior", "number":"2026-099",
        "total":"4398.00", "balance":"0", "externally_settled":"on",
        "evidence_source":"Synthetic example", "evidence_label":"reviewed_coverage",
        "weeks":[week.pk]})
    archive = LegacyInvoice.objects.get()
    review = browser.post(reverse("legacy_detail", args=[archive.pk]),
                          {"review_confirmed":"on"}, follow=True)
    assert b"already allocated to an app invoice" in review.content
    archive.refresh_from_db()
    assert archive.reviewed_at is None and not get_selectable_weeks(invoice.client)
    assert Invoice.objects.count() == 1 and not JournalEntry.objects.exists()
    assert hashlib.sha256(get_pdf_bytes(Invoice.objects.get())[0]).hexdigest() == sys.argv[2]
    print("PASS restored invoice, overlap refused, trial balance coverage", coverage, file=sys.stderr)
""", sys.argv[1], digest], check=True)
`;

async function withBook(check, scenario = 'standard') {
  const python = process.platform === 'win32' ? '.venv/Scripts/python.exe' : '.venv/bin/python';
  const fixtureProcess = spawn(python, ['-u','-c',fixture,scenario], {windowsHide:true, stdio:['pipe','pipe','inherit']});
  const finished = new Promise(resolve => fixtureProcess.on('exit', resolve));
  let browser;
  try {
    const lines = createInterface({input:fixtureProcess.stdout});
    const {value} = await lines[Symbol.asyncIterator]().next();
    assert(value);
    const [port, password] = value.split(' ');
    browser = await chromium.launch({channel:'chrome', headless:true});
    const context = await browser.newContext({baseURL:'http://127.0.0.1:' + port, hasTouch:scenario==='month'});
    const page = await context.newPage();
    page.setDefaultTimeout(6000);
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.goto('/setup/');
    await page.fill('#id_code',password);
    await page.fill('#id_business','Sample & Sons');
    await page.fill('#id_new_password1',password);
    await page.fill('#id_new_password2',password);
    await page.locator('form:has(#id_code) button').first().click();
    const login=async()=>{
      await page.fill('#id_username','owner');
      await page.fill('#id_password',password);
      await page.locator('form:has(#id_username) button').first().click();
    };
    await login();
    assert.equal((await context.request.get('/setup/')).status(),404);
    await check({page,login,context,assert,scenario});
    assert.deepEqual(errors, []);
  } finally {
    fixtureProcess.stdin.end();
    if (browser) await browser.close();
    const status = await finished;
    assert.equal(status, 0, 'Book and recovery checks failed for ' + scenario);
    console.log('PASS stored records', scenario);
  }
}


async function walkthrough({page, login, context, scenario}) {
  const button = name => page.getByRole('button', {name, exact:true});
  const resume = () => page.getByRole('link', {name:'Resume setup'}).click();
  const next = () => button('Continue').click();
  const skip = () => button('Skip for now').click();
  const back = () => button('Back').click();
  const errors = [];
  page.on('response', r => { if (r.status() >= 500) errors.push(r.url()); });
  page.on('dialog', async dialog => { errors.push(dialog.type()); await dialog.dismiss(); });
  const layout = async label => {
    for (const width of [1280, 360]) {
      await page.setViewportSize({width, height:820});
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
      assert(overflow <= 1, label + ' overflow by ' + overflow + ' at ' + width);
      assert(!(await page.innerText('main')).includes('{#'));
      if (process.env.BOOKS_SCREENSHOT_DIR) {
        const file = require('node:path').join(process.env.BOOKS_SCREENSHOT_DIR,
          scenario + '-' + label + '-' + width + '.png');
        await page.screenshot({path:file, fullPage:true});
      }
    }
  };
  await page.emulateMedia({reducedMotion:scenario === 'new' ? 'reduce' : 'no-preference'});
  if (scenario === 'switch') {
    await button('Explore Books first').press('Enter');
    await resume();
  } else {
    await button('Set up your books').press('Enter');
  }
  await layout('address');
  await next();
  await page.fill('#id_name','Company <Sample> & Co');
  await page.fill('#id_postal_address','1 Sample Way\nExample City');
  await page.fill('#id_contact_details','<b>example</b>');
  assert.equal(await page.locator('#sender-preview b').count(),0);
  await page.fill('#id_phone','555-0100');
  assert.match(await page.innerText('#sender-preview'),/555-0100/);
  await page.fill('#id_phone','');
  assert(await page.isHidden('#preview-phone'));
  await layout('sender');
  await button('Save and exit').click();
  await context.clearCookies();
  await page.goto('/');
  await login();
  await resume();
  assert.equal(await page.inputValue('#id_name'),'Company <Sample> & Co');
  const stale = await context.newPage();
  await stale.goto(page.url());
  await next();
  const [response] = await Promise.all([
    stale.waitForResponse(r => r.request().method() === 'POST', {timeout:6000}),
    stale.getByRole('button',{name:'Continue',exact:true}).click()
  ]);
  assert.equal(response.status(),409);
  await stale.close();
  await page.locator('input[value="'+scenario+'"]').check();
  await next();
  const advanced = page.locator('details:has(#id_late_payment_wording)');
  assert.equal(await advanced.getAttribute('open'),null);
  await page.fill('#id_payment_to','Sample instructions');
  await page.selectOption('#id_default_payment_term',{index:1});
  assert.equal(await page.innerText('#sample-terms-label'),
    await page.innerText('#id_default_payment_term option:checked'));
  await advanced.locator('summary').click();
  await page.fill('#id_late_payment_wording','Please contact us.');
  assert.match(await page.innerText('#invoice-sample'), /Please contact us/);
  await page.fill('#id_late_payment_wording','');
  assert(await page.isHidden('#sample-late'));
  await layout('invoice');
  await next();
  await layout('customer');
  await skip();
  if (scenario === 'billing_now') {
    await back();
    await page.fill('#id_new_client_name','Example customer');
    await page.fill('#id_new_service_name','Sample consulting');
    await page.fill('#id_hourly_rate','109.95');
    await page.fill('#id_effective_from','2026-12-07');
    await next();
    await back();
    assert.equal(Number(await page.inputValue('#id_hourly_rate')),109.95);
    await next();
    const monday = page.getByLabel('First expected Monday', {exact:false});
    await monday.fill('2026-12-08');
    await button('Continue').press('Enter');
    const alert = page.getByRole('alert').filter({hasText:'must start on a Monday'});
    await alert.waitFor({state:'visible'});
    assert.equal(await monday.inputValue(),'2026-12-08');
    assert.equal(await monday.getAttribute('aria-invalid'),'true');
    await layout('invalid-week');
    await monday.fill('2026-12-07');
    await layout('week');
    await next();
    await back();
    assert.match(await page.innerText('#week-availability'),/Needs confirmation/i);
    await next();
    await page.fill('#id_new_account_name','Sample checking');
    await page.selectOption('#id_account_type','checking');
    // Unreviewed business statements must trigger Partial. A personal account
    // with no business activity is outside the business report's scope.
    await page.locator('[name=ownership][value=business]').check();
    await button('Save and exit').click();
    await resume();
    assert.match(await page.innerText('#id_account_choice option:checked'), /Sample checking/);
    await next();
  } else {
    await skip();
    await skip();
  }
  await layout('review');
  await page.getByText('Create first backup', {exact:false}).first().click();
  assert.match(await page.innerText('main'),/server.py first-backup/);
  await skip();
  await button('Finish setup').press('Enter');
  await page.locator('.setup-fireworks').waitFor({state:'attached'});
  if (scenario === 'new') {
    assert.equal(await page.locator('.setup-fireworks i').first().evaluate(el=>el.getAnimations().length),0);
  }
  await layout('finished');
  const action = page.locator('main a.btn').first();
  const label = await action.innerText();
  if (scenario === 'billing_now') assert.match(label,/Record my first week/);
  if (scenario === 'switch') assert.match(label,/Continue migrating/);
  const target = await action.getAttribute('href');
  assert.equal((await context.request.get(target)).status(),200);
  const fresh = await page.reload();
  assert.equal(fresh.request().method(),"GET");
  assert.equal(fresh.status(),200);
  assert.equal(await page.locator('.setup-fireworks').count(),0);
  await page.goto('/');
  assert.equal(await page.getByRole('link',{name:'Resume setup'}).count(),0);
  assert(await page.isVisible('#backup-reminder'));
  assert.equal(await page.isVisible('#migration-reminder'),scenario!=='new');
  assert.deepEqual(errors,[]);
  console.log('PASS',scenario,label,target);
}

async function offlineHelp() {
  const browser = await chromium.launch({channel:'chrome',headless:true});
  try {
    const page = await browser.newPage({offline:true});
    page.setDefaultTimeout(5000);
    await page.goto(require('node:url').pathToFileURL('docs/manuals/Books.html').href);
    for (const [term, id] of [['billing now', 'setup'], ['first-backup', 'first']]) {
      await page.fill('#find-topic', term);
      await page.locator('#topics a[href="#'+id+'"]').click();
      assert.equal(new URL(page.url()).hash,'#'+id);
      assert(await page.isVisible('#'+id));
    }
    console.log('PASS offline manual search');
  } finally {
    await browser.close();
  }
}

module.exports = {withBook, walkthrough};
if (require.main === module) (async () => {
  await offlineHelp();
  for (const scenario of ['billing_now','switch','new']) {
    await withBook(walkthrough,scenario);
  }
})().catch(error => {console.error(error);process.exitCode = 1;});
