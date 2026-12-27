// Chrome walkthrough of a disposable, loopback-only book. Run from the repo root.
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const {createInterface} = require('node:readline');
const {chromium} = require('playwright');

const fixture = String.raw`
import os, secrets, sys, tempfile, threading
from datetime import date
from pathlib import Path
from wsgiref.simple_server import make_server
with tempfile.TemporaryDirectory(prefix="books-weekend-") as root:
    os.environ.update(DJANGO_SETTINGS_MODULE="config.settings", DJANGO_DATA_DIR=root,
                      DJANGO_DEBUG="1", DJANGO_ALLOWED_HOSTS="127.0.0.1",
                      DJANGO_SECRET_KEY=secrets.token_urlsafe(48))
    import django
    django.setup()
    from django.core.management import call_command
    from django.core.wsgi import get_wsgi_application
    from django.db import connection
    from django.contrib.auth.models import User
    from core.tests_m2_001 import _make_base
    from core.workweeks import _create_batch, confirm_week
    from core.invoices import create_draft
    assert Path(connection.settings_dict["NAME"]).resolve().parent == Path(root).resolve()
    call_command("migrate", verbosity=0)
    password = secrets.token_urlsafe(32)
    User.objects.create_user("tester", password=password)
    _, client, _, engagement = _make_base()
    week, = _create_batch(engagement, [date(2026, 3, 30)])
    if sys.argv[1] == "month":
        from decimal import Decimal
        from core.workweeks import add_adjustment
        add_adjustment(week, date(2026, 4, 4), "Extra work", Decimal("3"))
    confirm_week(week, "tester")
    draft = create_draft(client)
    pending, following = _create_batch(engagement, [date(2026, 4, 6), date(2026, 4, 13)])
    scenario_ids = []
    if sys.argv[1] == "payments":
        from datetime import timedelta
        from django.utils.timezone import localdate
        from core.models import EffectiveRate, FinancialAccount
        from core.invoices import add_allocation
        from core.finalize import finalize_invoice, mark_submitted
        from core.payments import record_payment, confirm_payment, target_balance_cents
        today = localdate()
        EffectiveRate.objects.create(engagement=engagement,
            effective_from=date(2026, 1, 1), hourly_cents=40000)
        for work, delay in [(week, 30), (pending, 15), (following, 45)]:
            if work != week:
                confirm_week(work, "tester")
            bill = draft if work == week else create_draft(client)
            add_allocation(bill, work)
            issued = finalize_invoice(bill, today + timedelta(days=delay), due_date_override=True)
            mark_submitted(issued, "Synthetic billing test")
            assert target_balance_cents(issued) == 1600000
            scenario_ids.append(issued.pk)
        account = FinancialAccount.objects.create(name="Test checking", account_type="bank",
                                                  ownership="business")
        for cents in (2000000, 10000):
            payment = record_payment(client, cents, request_id="browser-" + str(cents))
            scenario_ids.append(confirm_payment(payment, today, account).pk)
    with make_server("127.0.0.1", 0, get_wsgi_application()) as server:
        def stop():
            sys.stdin.read()
            server.shutdown()
        threading.Thread(target=stop, daemon=True).start()
        print(server.server_port, password, engagement.pk, week.pk, draft.pk, pending.pk, following.pk, *scenario_ids)
        server.serve_forever()
    connection.close()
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
    const [port, password, engagement, week, draft, pending, following, ...scenarioIds] = value.split(' ');
    browser = await chromium.launch({channel:'chrome', headless:true});
    const context = await browser.newContext({baseURL:'http://127.0.0.1:' + port});
    const page = await context.newPage();
    page.setDefaultTimeout(6000);
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.goto('/accounts/login/');
    await page.fill('#id_username','tester');
    await page.fill('#id_password',password);
    await page.click('button[type=submit]');
    await check({page, engagement, week, draft, pending, following, scenarioIds});
    assert.deepEqual(errors, []);
  } finally {
    fixtureProcess.stdin.end();
    if (browser) await browser.close();
    assert.equal(await finished,0);
  }
}

async function checkBilling({page, engagement, week, draft}) {
    await page.goto('/business/');
    assert.equal(await page.inputValue('#id_followup_weekday'), 'mon');
    await page.goto('/engagements/' + engagement + '/');
    await page.fill('#id_effective_from','2026-03-30');
    await page.fill('#id_hourly_rate','100');
    await page.fill('#id_weekend_rate','150');
    await page.getByRole('button',{name:'Add rate'}).click();
    await page.getByText(/weekends \$150\.00/).first().waitFor();
    await page.goto('/work/' + week + '/');
    await page.fill('#correction-reason','Saturday support');
    await page.getByRole('button',{name:'Change confirmed hours'}).click();
    await page.fill('#id_service_date','2026-04-04');
    await page.fill('#id_category','Support');
    await page.fill('#id_hours','3');
    assert.match(await page.innerText('#correction-amount'), /\+\$450\.00/);
    await page.click('#confirm-hours');
    await page.waitForSelector('#change-hours-heading');
    await page.goto('/invoices/' + draft + '/?step=work');
    await page.check('#week_' + week);
    await page.getByRole('button',{name:'Check amount'}).click();
    await page.getByText(/Last checked total/).waitFor();
    assert.match(await page.innerText('body'), /\$4450\.00/);
    await page.getByRole('button',{name:'Add selected weeks'}).click();
    assert.match(await page.innerText('body'), /Weekend · 3\.00 hours × \$150\.00/);
    console.log('PASS: settings, engagement rates, Saturday correction, preview and draft.');
}
module.exports = {withBook};
if (require.main === module) {
  withBook(checkBilling).catch(error => {console.error(error); process.exitCode = 1;});
}
