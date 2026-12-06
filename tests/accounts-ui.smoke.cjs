// Browser interaction test with a mocked PHP API. No broker, real credentials, or PHP login bypass is deployed.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');

const root = path.resolve(__dirname, '..');
const origin = 'https://www.ctrader.nexsights.co';
const watchdog = setTimeout(() => { console.error('Browser smoke timed out'); process.exit(1); }, 90000);
watchdog.unref();

async function main() {
  const source = await fs.readFile(path.join(root, 'examples/php/accounts-vault.php'), 'utf8');
  const html = source.slice(source.indexOf('<!doctype html>')).replace('<?= $csrf ?>', 'fixture-csrf');
  const stored = new Map();
  let configured = false, session = null, serial = 0, releaseReveal, revealStarted, delayReveal = false;
  const errors = [];
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
    page.setDefaultTimeout(10000);
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url());
      assert.equal(url.origin, origin);
      if (url.pathname.endsWith('/ctrader-api.php')) {
        const resource = url.searchParams.get('resource');
        const body = JSON.parse(request.postData() || '{}');
        const headers = request.headers();
        if (request.method() !== 'GET') assert.equal(headers['x-csrf-token'], 'fixture-csrf');
        const key = `${url.searchParams.get('environment')}:${url.searchParams.get('account_id')}`;
        let result;
        if (resource === 'account_catalog') {
          result = { accounts: [
            { account_id: '7', trader_login: '7001', environment: 'demo', available_for_operations: true },
            { account_id: '8', trader_login: '8001', environment: 'live', available_for_operations: false },
            { account_id: '9', trader_login: '9001', environment: 'demo', available_for_operations: false },
          ] };
        } else if (resource === 'vault_status') {
          result = { configured, locked: !session || headers['x-vault-session'] !== session, entries: stored.size };
        } else if (resource === 'vault_entries') {
          result = { entries: [...stored.values()].map(({ secret, ...entry }) => entry) };
        } else if (resource === 'vault_audit') {
          result = { events: [] };
        } else if (['vault_setup', 'vault_unlock', 'vault_password'].includes(resource)) {
          if (resource === 'vault_password') {
            assert.equal(headers['x-vault-session'], session);
            for (const entry of stored.values()) entry.version += 1;
          }
          configured = true;
          session = String(++serial).padStart(43, 's');
          result = { vault_session: session, idle_timeout_seconds: 600 };
        } else if (resource === 'vault_lock') {
          session = null; result = { locked: true };
        } else {
          assert.equal(headers['x-vault-session'], session);
          assert.ok(session, 'Secret operations require an unlock session');
          if (resource === 'vault_secret' && request.method() === 'PUT') {
            assert.equal(body.expected_version, stored.get(key)?.version || 0);
            const { expected_version, ...secret } = body;
            const entry = { environment: url.searchParams.get('environment'), account_id: url.searchParams.get('account_id'),
              version: expected_version + 1, secret };
            stored.set(key, entry); result = { saved: true, version: entry.version };
          } else if (resource === 'vault_reveal') {
            if (delayReveal) {
              revealStarted();
              await new Promise(resolve => { releaseReveal = resolve; });
            }
            result = stored.get(key);
          } else if (resource === 'vault_secret' && request.method() === 'DELETE') {
            assert.equal(Number(url.searchParams.get('expected_version')), stored.get(key).version);
            stored.delete(key); result = { deleted: true };
          } else throw new Error(`Unexpected resource ${resource}`);
        }
        return route.fulfill({ contentType: 'application/json', body: JSON.stringify(result) });
      }
      if (url.pathname.endsWith('/accounts-vault.php')) return route.fulfill({ contentType: 'text/html', body: html,
        headers: { 'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'" } });
      if (url.pathname.endsWith('/favicon.ico')) return route.fulfill({ status: 204 });
      const file = path.basename(url.pathname);
      const location = file === 'web-client.js' ? path.join(root, 'examples', file) : path.join(root, 'examples/php', file);
      return route.fulfill({ contentType: file.endsWith('.css') ? 'text/css' : 'text/javascript', body: await fs.readFile(location, 'utf8') });
    });

    await page.goto(origin + '/integrations/accounts-vault.php');
    await page.waitForFunction(() => document.querySelectorAll('.account-card').length === 3);
    await page.fill('#master-password', 'fixture only master passphrase');
    await page.fill('#master-confirm', 'fixture only master passphrase');
    await page.click('#master-submit');
    await page.waitForFunction(() => document.getElementById('notice').textContent.startsWith('Vault unlocked.'));
    assert.equal(await page.inputValue('#master-password'), '');
    await page.fill('#secret-username', 'fixture-user');
    await page.fill('#secret-password', 'fixture-account-secret');
    await page.fill('#secret-server', 'ICMarketsSC-cTrader04');
    await page.click('#save-secret');
    await page.waitForFunction(() => document.getElementById('notice').textContent.startsWith('Encrypted secret saved'));
    assert.equal(await page.inputValue('#secret-password'), '');
    assert.equal(stored.get('demo:7').secret.server, 'ICMarketsSC-cTrader04');
    await page.click('#reveal-secret');
    await page.waitForFunction(() => document.getElementById('secret-password').value === 'fixture-account-secret');
    assert.equal(await page.getAttribute('#secret-password', 'type'), 'password');
    await page.click('#show-password');
    assert.equal(await page.getAttribute('#secret-password', 'type'), 'text');
    await page.selectOption('#account-selector', JSON.stringify(['live', '8']));
    assert.equal(await page.inputValue('#secret-password'), '');
    await page.fill('#secret-password', 'fixture-live-secret');
    await page.click('#save-secret');
    await page.waitForFunction(() => document.getElementById('notice').textContent.includes('saved for live account 8'));
    assert.equal(stored.get('live:8').secret.password, 'fixture-live-secret');

    delayReveal = true;
    const started = new Promise(resolve => { revealStarted = resolve; });
    await page.selectOption('#account-selector', JSON.stringify(['demo', '7']));
    await page.click('#reveal-secret'); await started;
    await page.selectOption('#account-selector', JSON.stringify(['live', '8']));
    const delayedResponse = page.waitForResponse(response => response.url().includes('resource=vault_reveal'));
    releaseReveal(); await delayedResponse; delayReveal = false;
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)));
    assert.equal(await page.inputValue('#secret-password'), '', 'Late reveal must not fill another account form');

    await page.click('#lock');
    await page.waitForFunction(() => document.getElementById('vault-badge').textContent === 'Vault locked');
    assert.equal(await page.isDisabled('#secret-password'), true);
    await page.fill('#master-password', 'fixture only master passphrase');
    await page.click('#master-submit');
    await page.waitForFunction(() => document.getElementById('notice').textContent.startsWith('Vault unlocked.'));
    await page.click('#password-change-panel summary');
    await page.fill('#current-master', 'fixture only master passphrase');
    await page.fill('#new-master', 'fixture replacement passphrase');
    await page.fill('#confirm-new-master', 'fixture replacement passphrase');
    await page.click('#change-password');
    await page.waitForFunction(() => document.getElementById('notice').textContent.startsWith('Master password changed.'));
    assert.equal(await page.inputValue('#new-master'), '');
    await page.click('#delete-secret');
    await page.waitForFunction(() => document.getElementById('notice').textContent.startsWith('Saved secret deleted'));
    assert.equal(stored.has('live:8'), false);
    assert.equal(stored.has('demo:7'), true);
    await page.setViewportSize({ width: 390, height: 844 });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true, 'Mobile page must not overflow');
    assert.equal(await page.evaluate(() => localStorage.length + sessionStorage.length), 0);
    assert.deepEqual(errors, []);
    console.log('Browser workflow passed: account selection, vault setup/unlock, save/reveal, account-switch race, lock, rotation, deletion, mobile layout.');
  } finally { await browser.close(); clearTimeout(watchdog); }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
