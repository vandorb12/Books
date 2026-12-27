// M12-008 browser installer regression (DECISIONS.md DEC-NET-001, DEC-NET-002,
// DEC-NET-007; M12_TICKETS.md 008): built-in HTTPS defaults, the retained proxy
// flow with its old validation, reset behavior, mobile layout and the fresh
// built-in network marker inside the downloaded package. The M12-009 guided trust
// coverage (DECISIONS.md DEC-NET-002; M12_TICKETS.md 009 Guided trust) checks the
// collapsed "Trust this device" guide, its local certificate fingerprint check and
// its removal in proxy mode. Local file only: no
// network, no service, no real kit or owner data. A built kit directory may be
// supplied with --kit <dir> or BOOKS_PREPARE_KIT; otherwise a synthetic kit is
// rendered into a temporary directory from deploy/native/prepare.html.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const zlib = require('node:zlib');
const crypto = require('node:crypto');
const {pathToFileURL} = require('node:url');
const {chromium} = require('playwright');

const TEMPLATE = path.join(__dirname, '..', 'deploy', 'native', 'prepare.html');

// --- synthetic kit -----------------------------------------------------------
function tarMember(name, data, mode = '0000644', type = '0') {
  const h = Buffer.alloc(512);
  Buffer.from(name, 'utf8').copy(h, 0);
  h.write(mode, 100); h.write('0000000', 108); h.write('0000000', 116);
  h.write(data.length.toString(8).padStart(11, '0'), 124);
  h.write('0000000000', 136); h.write('        ', 148);
  h.write(type, 156); h.write('ustar', 257); h.write('00', 263);
  let sum = 0; for (const b of h) sum += b;
  h.write(sum.toString(8).padStart(6, '0') + '\0 ', 148);
  return Buffer.concat([h, data, Buffer.alloc((512 - data.length % 512) % 512)]);
}
const tarBuild = members => Buffer.concat(
  [...members.map(([name, data, mode, type]) => tarMember(name, data, mode, type)),
  Buffer.alloc(1024)]);

function arMember(name, data) {
  const h = (name + '/').padEnd(16) + '0'.padEnd(12) + '0'.padEnd(6) + '0'.padEnd(6)
    + '100644'.padEnd(8) + String(data.length).padEnd(10) + String.fromCharCode(96, 10);
  return Buffer.concat([Buffer.from(h, 'latin1'), data, Buffer.alloc(data.length % 2)]);
}

function syntheticKit(dir) {
  const payload = zlib.gzipSync(tarBuild([['opt/books/release.json',
    Buffer.from(JSON.stringify({release: 'test-release'}))]]));
  fs.writeFileSync(path.join(dir, 'Books-Ubuntu.payload'), payload);
  const control = Buffer.concat([Buffer.from('!<arch>\n', 'latin1'),
    arMember('debian-binary', Buffer.from('2.0\n')),
    arMember('control.tar.gz', zlib.gzipSync(tarBuild([['control',
      Buffer.from('Package: books-preview\nVersion: 0.9.0\nArchitecture: amd64\n')]])))]);
  let html = fs.readFileSync(TEMPLATE, 'utf8');
  html = html.replace('__CONTROL__', control.toString('base64'))
    .replaceAll('__RELEASE__', 'test-release')
    .replaceAll('__DEB_VERSION__', '0.9.0')
    .replaceAll('__OS__', '24.04')
    .replace('__FORMATS__', JSON.stringify({deb: ['Books-Ubuntu.payload',
      crypto.createHash('sha256').update(payload).digest('hex')]}))
    .replace('__LXC_OPTION__', '');
  assert(!/__[A-Z][A-Z0-9_]*__/.test(html), 'the synthetic page kept a placeholder');
  fs.writeFileSync(path.join(dir, 'Prepare Books.html'), html, 'utf8');
  return {page: path.join(dir, 'Prepare Books.html'),
    payload: path.join(dir, 'Books-Ubuntu.payload'), release: 'test-release'};
}

// --- package readers ---------------------------------------------------------
function debDataTar(buf, member = 'data.tar.gz') {
  assert.equal(buf.subarray(0, 8).toString('latin1'), '!<arch>\n', 'the .deb lost its ar prefix');
  const parts = {};
  let off = 8;
  while (off + 60 <= buf.length) {
    const h = buf.subarray(off, off + 60).toString('latin1');
    const size = parseInt(h.slice(48, 58).trim(), 10);
    assert(Number.isFinite(size), 'unusable ar header at ' + off);
    parts[h.slice(0, 16).trim().replace(/\/$/, '')] = buf.subarray(off + 60, off + 60 + size);
    off += 60 + size + (size % 2);
  }
  for (const name of ['debian-binary', 'control.tar.gz', 'data.tar.gz'])
    assert(parts[name], 'the .deb lost the ar member ' + name);
  return zlib.gunzipSync(parts[member]);
}

function tarEntries(tar) {
  const entries = [];
  for (let off = 0; off + 512 <= tar.length; off += 512 + 512 * Math.ceil(
    parseInt(tar.subarray(off + 124, off + 136).toString('latin1').split('\0')[0] || '0', 8) / 512)) {
    const h = tar.subarray(off, off + 512);
    if (h[0] === 0) break;
    const field = (start, end) => h.subarray(start, end).toString('latin1').split('\0')[0].trim();
    const name = field(0, 100);
    const size = parseInt(field(124, 136), 8);
    const sumView = Buffer.from(h); sumView.fill(0x20, 148, 156);
    let sum = 0; for (const b of sumView) sum += b;
    assert.equal(parseInt(field(148, 154), 8), sum, 'tar header checksum failed for ' + name);
    assert.equal(field(257, 263), 'ustar', 'tar magic failed for ' + name);
    entries.push({name, mode: parseInt(field(100, 108), 8), type: String.fromCharCode(h[156]),
      uid: parseInt(field(108, 116), 8), gid: parseInt(field(116, 124), 8), size,
      data: tar.subarray(off + 512, off + 512 + size)});
  }
  return entries;
}

const entryFor = (entries, name) => entries.find(e => e.name === name);

// --- guided trust fixtures ---------------------------------------------------
// Synthetic bytes stand in for a root certificate's DER body: the checker only ever
// hashes what the PEM block decodes to, so no real certificate is needed here.
function pemOf(body, blocks = 1) {
  const one = '-----BEGIN CERTIFICATE-----\n'
    + body.toString('base64').replace(/(.{64})/g, '$1\n')
    + '\n-----END CERTIFICATE-----\n';
  return one.repeat(blocks);
}

function trustFiles(dir, der) {
  const files = {root: path.join(dir, 'books-root.crt'), two: path.join(dir, 'two-certs.crt'),
    key: path.join(dir, 'with-a-private-key.crt'), big: path.join(dir, 'too-large.crt'),
    junk: path.join(dir, 'not-a-certificate.crt')};
  fs.writeFileSync(files.root, pemOf(der));
  fs.writeFileSync(files.two, pemOf(der, 2));
  fs.writeFileSync(files.key, pemOf(der) + '-----BEGIN PRIVATE KEY-----\n'
    + Buffer.alloc(48).toString('base64') + '\n-----END PRIVATE KEY-----\n');
  fs.writeFileSync(files.big, pemOf(Buffer.alloc(33 * 1024)));
  fs.writeFileSync(files.junk, 'not a certificate at all\n');
  return files;
}

const trustSaid = page => page.innerText('#truststate').then(text => text.trim());

async function trustCheck(page, file, fingerprint) {
  if (file) await page.setInputFiles('#crt', file);
  await page.fill('#fprint', fingerprint);
  await page.click('#check');
  await page.waitForFunction(() => document.getElementById('truststate').textContent.trim() !== '');
  return trustSaid(page);
}

// --- checks ------------------------------------------------------------------
async function checkOverflow(page, label) {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
  assert(overflow <= 1, label + ' overflows by ' + overflow + 'px');
}

async function prepareAndDownload(page, saved, label) {
  const before = (await page.innerText('#code')).trim();
  await page.click('#prepare');
  await page.locator('#output:not([hidden])').waitFor({state: 'visible'});
  const code = (await page.innerText('#code')).trim();
  assert(/^[0-9a-f]{40}$/.test(code), label + ': the installation code is not 40 hex digits');
  assert(code !== before, label + ': a fresh preparation reused the installation code');
  assert.equal((await page.innerText('#state')).trim(), '', label + ': preparation reported an error');
  for (const el of await page.locator('input,select,button').all())
    assert(await el.isEnabled(), label + ': a control stayed disabled after preparation');
  const [download] = await Promise.all([page.waitForEvent('download'), page.click('#save')]);
  await download.saveAs(saved);
  const buf = fs.readFileSync(saved);
  const control = tarEntries(debDataTar(buf, 'control.tar.gz')).find(e => e.name === 'control');
  const version = control.data.toString().match(/^Version: (\S+)$/m)[1];
  assert.equal(download.suggestedFilename(), 'books-preview_' + version + '_amd64.deb', label + ': download name');
  const {profile} = profileOf(buf);
  assert.equal(profile.pairing, crypto.createHash('sha256').update(code).digest('hex'),
    label + ': pairing digest does not match the displayed code');
  return buf;
}

function profileOf(buf) {
  const entries = tarEntries(debDataTar(buf));
  for (const entry of entries) {
    const name = entry.name.replace(/^\.\//, '');
    assert(/^(etc|usr|opt|var)(\/|$)/.test(name) || entry.type === 'L',
      'unexpected operating-system path in the Debian package: ' + name);
    assert(!['etc/passwd', 'etc/shadow', 'etc/machine-id', 'usr/bin/bash'].includes(name),
      'the Debian package contains an OS file: ' + name);
  }
  const profile = JSON.parse(entryFor(entries, 'etc/books/installation.json').data.toString('utf8'));
  assert.match(profile.pairing, /^[0-9a-f]{64}$/, 'pairing is not a SHA-256 hex');
  assert.match(profile.installation_id, /^[0-9a-f]{32}$/, 'installation_id is not 32 hex');
  assert.match(profile.bootstrap, /^[0-9a-f]{32,128}$/, 'bootstrap is unusable');
  assert.match(profile.release, /^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$/, 'release name is unusable');
  return {entries, profile};
}

async function main() {
  const kitArg = process.argv.indexOf('--kit');
  const kit = kitArg >= 0 ? process.argv[kitArg + 1] : process.env.BOOKS_PREPARE_KIT;
  const scratch = fs.mkdtempSync(path.join(os.tmpdir(), 'books-prepare-'));
  let pagePath, payloadPath, release, templatePath, targetOS;
  if (kit) {
    pagePath = path.join(kit, 'Prepare Books.html');
    assert(fs.existsSync(pagePath), 'the kit carries no Prepare Books.html: ' + kit);
    const html = fs.readFileSync(pagePath, 'utf8');
    const table = JSON.parse(html.match(/const files=(\{.*?\});/)[1]);
    assert(table.deb, 'the kit page offers no deb installer');
    if (table.lxc) {
      templatePath = path.join(kit, table.lxc[0]);
      targetOS = table.lxc[0] === 'Books-LXC-26.04.payload' ? '26.04' : '24.04';
    }
    payloadPath = path.join(kit, table.deb[0]);
    assert(fs.existsSync(payloadPath), 'the kit payload is missing: ' + payloadPath);
    const manifest = path.join(kit, 'manifest.json');
    release = fs.existsSync(manifest) ? JSON.parse(fs.readFileSync(manifest, 'utf8')).release : null;
  } else {
    const kitDir = syntheticKit(scratch);
    [pagePath, payloadPath, release] = [kitDir.page, kitDir.payload, kitDir.release];
  }
  const browser = await chromium.launch({channel: 'chrome', headless: true});
  try {
    const context = await browser.newContext({acceptDownloads: true, viewport: {width: 1280, height: 900}});
    const page = await context.newPage();
    async function openDebInstaller() {
      // The dual-format kit offers the Proxmox template first.
      await page.goto(pathToFileURL(pagePath).href);
      await page.selectOption('#target', 'deb');
    }
    if (templatePath) {
      await page.goto(pathToFileURL(pagePath).href);
      await page.selectOption('#target', 'lxc');
      assert((await page.innerText('#pick')).includes(path.basename(templatePath)));
      await page.setInputFiles('#payload', templatePath);
      await page.click('#prepare');
      await page.locator('#output:not([hidden])').waitFor({timeout: 180000});
      const [download] = await Promise.all([page.waitForEvent('download'), page.click('#save')]);
      assert.equal(download.suggestedFilename(), 'ubuntu-' + targetOS + '-books_1.0-1_amd64.tar.gz');
      const saved = path.join(scratch, 'guest.tar.gz');
      await download.saveAs(saved);
      // Inspect only the browser-added prefix. Avoid inflating a whole guest into memory.
      const stream = fs.createReadStream(saved).pipe(zlib.createGunzip());
      let prefix = Buffer.alloc(0);
      for await (const block of stream) {
        prefix = Buffer.concat([prefix, block]);
        if (prefix.length >= 4608) break;
      }
      const entries = tarEntries(prefix.subarray(0, 4608));
      const config = JSON.parse(entryFor(entries, 'etc/books/installation.json').data);
      assert.equal(config.mode, 'builtin');
      assert.equal(config.pairing, crypto.createHash('sha256').update((await page.innerText('#code')).trim()).digest('hex'));
      assert.equal(entryFor(entries, 'var/lib/books-network/fresh').data.toString(), config.installation_id);
      assert.equal(config.release, release);
      assert(!Object.keys(config).some(name => name.includes('lab')));
    }
    await openDebInstaller();

    // 1. Built-in HTTPS is the default: no hostname or proxy prompt, IPv6 on, Personal.
    assert.equal(await page.inputValue('#mode'), 'builtin', 'built-in HTTPS is not the default');
    assert.equal(await page.inputValue('#policy'), 'personal', 'Personal is not the default policy');
    assert(await page.isChecked('#ipv6'), 'the IPv6 switch is not on by default');
    assert(await page.locator('#proxyfields').isHidden(), 'proxy fields show in built-in mode');
    assert(await page.locator('#advanced').isVisible(), 'the advanced controls are missing');
    assert(!/http:\/\//.test(await page.content()), 'the installer offers plain HTTP');
    await checkOverflow(page, 'built-in page');

    // 2. Default built-in package: profile fields and the fresh network marker.
    await page.setInputFiles('#payload', payloadPath);
    let buf = await prepareAndDownload(page, path.join(scratch, 'default.deb'), 'default built-in');
    let {entries, profile} = profileOf(buf);
    assert.deepEqual(Object.keys(profile).sort(),
      ['bootstrap', 'installation_id', 'ipv6', 'mode', 'pairing', 'policy', 'release'],
      'the built-in profile lost or gained a field');
    assert.equal(profile.mode, 'builtin');
    assert.equal(profile.ipv6, true, 'the built-in profile did not carry the IPv6 switch on');
    assert.equal(profile.policy, 'personal', 'the built-in profile did not carry Personal');
    for (const name of ['var/', 'var/lib/']) {
      const dir = entryFor(entries, name);
      assert(dir && dir.type === '5' && dir.mode === 0o755 && dir.uid === 0 && dir.gid === 0,
        'the package lost the 0755 root:root ' + name);
    }
    const control = entryFor(entries, 'var/lib/books-network/');
    assert(control && control.type === '5' && control.mode === 0o700 && control.uid === 0 && control.gid === 0,
      'the package lost the 0700 root:root /var/lib/books-network');
    const fresh = entryFor(entries, 'var/lib/books-network/fresh');
    assert(fresh && fresh.type === '0' && fresh.mode === 0o600 && fresh.uid === 0 && fresh.gid === 0,
      'the first-boot marker is not a 0600 root:root file');
    assert.equal(fresh.data.toString('utf8'), profile.installation_id,
      'the first-boot marker does not name only this installation id');
    assert(entryFor(entries, 'etc/books/installation.json').mode === 0o644, 'the profile mode changed');
    assert(!release || profile.release === release, 'the profile release does not match the kit');

    // 3. Advanced settings travel: Managed and the IPv6 switch off.
    await page.click('#advanced summary');
    await page.selectOption('#policy', 'managed');
    await page.setChecked('#ipv6', false);
    await page.fill('#privateName', 'books..invalid');
    await page.click('#prepare');
    assert.match(await page.innerText('#state'), /private DNS hostname/);
    await page.fill('#privateName', 'books.home.arpa');
    buf = await prepareAndDownload(page, path.join(scratch, 'managed.deb'), 'managed built-in');
    ({entries, profile} = profileOf(buf));
    assert.equal(profile.host, 'books.home.arpa');
    assert.equal(profile.policy, 'managed', 'Managed did not reach the profile');
    assert.equal(profile.ipv6, false, 'the IPv6 switch off did not reach the profile');
    assert(entryFor(entries, 'var/lib/books-network/fresh'), 'the managed package lost its marker');

    // 4. A changed selection resets the preparation and swaps the visible flow.
    await page.selectOption('#mode', 'proxy');
    assert(await page.locator('#output').isHidden(), 'changing the mode kept a prepared installer open');
    assert.equal((await page.innerText('#code')).trim(), '', 'the installation code survived a reset');
    assert(await page.locator('#proxyfields').isVisible(), 'proxy mode shows no hostname or proxy field');
    assert(await page.locator('#advanced').isHidden(), 'the built-in advanced controls show in proxy mode');

    // 5. The retained proxy flow keeps its old validation and its old profile fields.
    await page.fill('#host', 'books');
    await page.fill('#proxy', '192.168.1.20');
    await page.click('#prepare');
    assert.match(await page.innerText('#state'), /private DNS hostname/, 'a hostname without a dot was accepted');
    await page.fill('#host', 'books.example.internal');
    await page.fill('#proxy', '192.168.1');
    await page.click('#prepare');
    assert.match(await page.innerText('#state'), /single proxy IPv4 address/, 'a short IPv4 was accepted');
    await page.fill('#proxy', '240.0.0.1');
    await page.click('#prepare');
    assert.match(await page.innerText('#state'), /single proxy IPv4 address/, 'a multicast IPv4 was accepted');
    await page.fill('#proxy', '192.168.1.20');
    buf = await prepareAndDownload(page, path.join(scratch, 'proxy.deb'), 'proxy');
    ({entries, profile} = profileOf(buf));
    assert.deepEqual(Object.keys(profile).sort(),
      ['bootstrap', 'host', 'installation_id', 'mode', 'pairing', 'proxy', 'release'],
      'the proxy profile lost or gained a legacy field');
    assert.equal(profile.mode, 'proxy');
    assert.equal(profile.host, 'books.example.internal');
    assert.equal(profile.proxy, '192.168.1.20');
    assert(!entries.some(e => e.name.startsWith('var/')), 'a proxy package carries a network marker');
    assert(entryFor(entries, 'etc/books/installation.json'), 'the proxy package lost its profile');
    assert.match(await page.innerText('#address'), /^https:\/\/books\.example\.internal\/$/,
      'the proxy visit address is not https');
    for (const li of await page.locator('#steps li.builtin').all())
      assert(await li.isHidden(), 'a built-in trust step shows in proxy mode');
    for (const li of await page.locator('#steps li.proxy').all())
      assert(await li.isVisible(), 'a proxy step is missing');

    const longHost = ['a'.repeat(63), 'b'.repeat(63), 'c'.repeat(63), 'd'.repeat(61)].join('.');
    await page.fill('#host', longHost);
    buf = await prepareAndDownload(page, path.join(scratch, 'long.deb'), 'long proxy hostname');
    assert.equal(profileOf(buf).profile.host, longHost);

    // 6. Phone width: no horizontal overflow in either mode, before or after preparing.
    await page.setViewportSize({width: 360, height: 640});
    await openDebInstaller();
    await checkOverflow(page, 'phone built-in page');
    await page.evaluate(() => document.getElementById('trust').open = true);
    await checkOverflow(page, 'phone trust guide');
    await page.setInputFiles('#payload', payloadPath);
    await page.click('#prepare');
    await page.locator('#output:not([hidden])').waitFor({state: 'visible'});
    await checkOverflow(page, 'phone prepared page');
    const trust = await page.innerText('#steps');
    assert.match(trust, /journalctl -u books/, 'the console fallback is missing from the steps');
    assert.match(trust, /sudo \/usr\/bin\/python3 -I -B -S \/opt\/books\/server\.py network-root/,
      'the public root export command is missing from the steps');
    assert.match(trust, /Public root fingerprint/, 'the fingerprint comparison step is missing');
    assert.match(trust, /never bypass a browser warning/i, 'the warning rule is missing');
    assert.match(trust, /DHCP reservation|static address/, 'the stable-address recommendation is missing');
    await page.selectOption('#mode', 'proxy');
    await page.fill('#host', 'books.example.internal');
    await page.fill('#proxy', '192.168.1.20');
    await checkOverflow(page, 'phone proxy page');
    // 7. Guided trust (DEC-NET-002): a collapsed local guide and a local fingerprint check.
    await page.setViewportSize({width: 1280, height: 900});
    await openDebInstaller();
    const guide = page.locator('#trust');
    assert(await guide.isVisible(), 'the guided trust guide is not available before a payload is chosen');
    assert(!(await guide.evaluate(el => el.open)), 'the guided trust guide is not collapsed');
    assert(await page.locator('#output').isHidden(), 'a fresh page already shows a saved installer');
    const der = Buffer.alloc(300);
    for (let i = 0; i < der.length; i++) der[i] = (i * 37 + 11) & 0xff;
    const certs = trustFiles(scratch, der);
    const digest = crypto.createHash('sha256').update(der).digest('hex');
    const guideText = await guide.evaluate(el => {
      el.open = true;
      return el.textContent;
    });
    for (const needed of [/private key can make a browser trust/, /Public root fingerprint/,
      /network-root/, /Trusted Root Certification Authorities/, /certmgr.msc/,
      /Never bypass a browser warning/, /Remove trust/])
      assert(needed.test(guideText), 'the guided trust guide lost ' + needed);

    // 7a. The checker hashes the DER bytes the PEM block decodes to and reports only a match.
    let said = await trustCheck(page, certs.root, digest);
    assert(/^Fingerprint matched/.test(said), 'the matching digest was not reported: ' + said);
    assert(/does not show the certificate is valid/.test(said) && /nothing was installed/.test(said),
      'the match message claims more than a fingerprint match: ' + said);
    assert.equal(await page.evaluate(() => document.getElementById('truststate').className), 'ok',
      'a match is not visually distinct from a refusal');

    // 7b. Colon pairs from a console listing are the same fingerprint.
    said = await trustCheck(page, null, digest.match(/../g).join(':'));
    assert(/^Fingerprint matched/.test(said), 'colon-separated console hex did not match: ' + said);

    // 7c. A mismatch fails closed, says how to retry, and a stale result is cleared on input.
    const wrong = digest.slice(0, 63) + (digest[63] === '0' ? '1' : '0');
    await page.fill('#fprint', wrong);
    assert.equal(await trustSaid(page), '', 'a stale match stayed on screen while the fingerprint changed');
    said = await trustCheck(page, null, wrong);
    assert(/do not match/.test(said) && !/matched/.test(said), 'a mismatched fingerprint did not fail closed: ' + said);
    assert(/do not install this certificate/i.test(said) && /check again/.test(said),
      'the mismatch gave no retry advice: ' + said);
    assert.equal(await page.evaluate(() => document.getElementById('truststate').className), '',
      'a mismatch is presented like a match');

    // 7d. Only one PEM certificate block, no private key, no more than 32 KiB, console hex only.
    await page.fill('#fprint', 'read the fingerprint from the server console');
    await page.click('#check');
    await page.waitForFunction(() => document.getElementById('truststate').textContent.trim() !== '');
    said = await trustSaid(page);
    assert(/64 hexadecimal digits/.test(said), 'a malformed console fingerprint was accepted: ' + said);
    for (const [label, file, pattern] of [
      ['an oversized certificate', certs.big, /larger than 32 KiB/],
      ['two certificates in one file', certs.two, /more than one certificate/],
      ['a file holding a private key', certs.key, /private key/],
      ['a file that is not PEM', certs.junk, /BEGIN and END lines/]]) {
      said = await trustCheck(page, file, digest);
      assert(pattern.test(said), label + ' was not refused: ' + said);
    }

    // 7e. A superseded check cannot land: changing the input while the digest is in flight
    // discards the result computed from the earlier values.
    await page.setInputFiles('#crt', certs.root);
    await page.fill('#fprint', digest);
    await page.evaluate(() => {
      document.getElementById('check').click();
      document.getElementById('fprint').dispatchEvent(new Event('input'));
    });
    await page.waitForTimeout(400);
    assert.equal(await trustSaid(page), '', 'a superseded fingerprint check still reported a result');
    said = await trustCheck(page, certs.root, digest);
    assert(/^Fingerprint matched/.test(said), 'checking again did not work: ' + said);

    // 7f. Preparing an installer leaves the guide usable, and using the guide never clears the
    // saved pairing output: the same guide serves a second device.
    await page.setInputFiles('#payload', payloadPath);
    await prepareAndDownload(page, path.join(scratch, 'device-one.deb'),
      'guided trust first device');
    const firstCode = (await page.innerText('#code')).trim();
    assert(await guide.isVisible(), 'preparing an installer removed the guided trust guide');
    assert.equal(await trustSaid(page), '', 'a fresh installer kept a different server’s match');
    assert.equal(await page.inputValue('#fprint'), '');
    said = await trustCheck(page, certs.root, digest);
    assert(/^Fingerprint matched/.test(said), 'the guide did not work for a second device: ' + said);
    assert.equal((await page.innerText('#code')).trim(), firstCode,
      'using the trust guide cleared the saved installation code');
    assert(await page.locator('#output:not([hidden])').isVisible(), 'using the trust guide closed the saved installer');
    await guide.locator('summary').click();
    await page.locator('#steps a[href="#trust"]').first().click();
    assert(await guide.evaluate(el => el.open), 'the trust link must expand the guide');
    const another = await browser.newPage();
    await another.goto(pathToFileURL(pagePath).href);
    await another.click('#trust summary');
    assert.match(await trustCheck(another, certs.root, digest), /^Fingerprint matched/);
    assert.equal(await another.innerText('#code'), '');
    await another.close();

    // 7g. Proxy mode hides and clears the guide: there the proxy manages its own certificate.
    await page.selectOption('#mode', 'proxy');
    assert(await guide.isHidden(), 'the built-in trust guide shows in proxy mode');
    assert.equal(await trustSaid(page), '', 'proxy mode kept a trust result on screen');
    assert.equal(await page.evaluate(() => document.getElementById('crt').files.length), 0,
      'proxy mode kept the certificate file chosen');
    assert.equal(await page.evaluate(() => document.getElementById('fprint').value), '',
      'proxy mode kept the console fingerprint');
    assert.equal((await page.innerText('#code')).trim(), '', 'proxy mode kept a built-in installer open');
    await page.selectOption('#mode', 'builtin');
    assert(await guide.isVisible(), 'the guide did not return in built-in mode');
    assert.equal(await trustSaid(page), '', 'the guide returned with a stale result');
    assert((await page.locator('#steps li.builtin a[href="#trust"]').count()) >= 2,
      'the built-in steps do not link to the guided trust guide');

    // 7h. The guide stores nothing, logs nothing and reaches nothing outside this page.
    assert(!/fetch\(|XMLHttpRequest|WebSocket|sendBeacon|localStorage|sessionStorage|indexedDB|import\(|console\.(log|info|debug|warn|error)/
      .test(fs.readFileSync(TEMPLATE, 'utf8')), 'the guided trust helper logs, stores or reaches outside the page');

    if (process.env.BOOKS_SCREENSHOT_DIR) {
      await page.setViewportSize({width: 1280, height: 2400});
      await page.screenshot({path: path.join(process.env.BOOKS_SCREENSHOT_DIR, 'prepare-installer.png'),
        fullPage: true});
    }
    console.log('prepare installer regression passed', kit ? '(built kit: ' + kit + ')' : '(synthetic kit)');
  } finally {
    await browser.close();
    fs.rmSync(scratch, {recursive: true, force: true});
  }
}

main().catch(err => { console.error('FAILED:', err.message); process.exit(1); });
