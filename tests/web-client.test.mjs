import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

const source = await readFile(new URL('../examples/web-client.js', import.meta.url), 'utf8');
const { createCTraderClient } = await import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);
globalThis.window = { location: { origin: 'https://www.ctrader.nexsights.co' } };

function fixture(responses) {
  const calls = [];
  globalThis.fetch = async (url, options) => {
    calls.push({ url: String(url), ...options });
    const result = responses.shift();
    if (result instanceof Error) throw result;
    assert.ok(result, 'Unexpected fetch');
    return { ok: !result.error, json: async () => result };
  };
  return { calls, client: createCTraderClient({ csrfToken: 'test-csrf-token' }) };
}

test('master password travels only in a CSRF-protected POST body and session handle stays private', async () => {
  const { calls, client } = fixture([{ vault_session: 'a'.repeat(43), idle_timeout_seconds: 600 }, { entries: [] }]);
  const result = await client.vaultSetup('test-only master password');
  assert.equal(calls[0].method, 'POST');
  assert.equal(calls[0].headers['X-CSRF-Token'], 'test-csrf-token');
  assert.equal(JSON.parse(calls[0].body).master_password, 'test-only master password');
  assert.ok(!calls[0].url.includes('password'));
  assert.ok(!('vault_session' in result));
  await client.vaultEntries();
  assert.equal(calls[1].headers['X-Vault-Session'], 'a'.repeat(43));
  assert.ok(!calls[1].headers.Authorization);
});

test('mapping request binds account ID, environment, version and CSRF without URL secrets', async () => {
  const { calls, client } = fixture([{ vault_session: 'a'.repeat(43) }, { saved: true }]);
  await client.vaultUnlock('test-only master password');
  await client.vaultSave('live', '9007199254740993', { expected_version: 2, password: 'private-broker-secret' });
  assert.equal(calls[1].method, 'PUT');
  assert.equal(calls[1].headers['X-CSRF-Token'], 'test-csrf-token');
  assert.equal(new URL(calls[1].url).searchParams.get('account_id'), '9007199254740993');
  assert.equal(new URL(calls[1].url).searchParams.get('environment'), 'live');
  assert.ok(!calls[1].url.includes('private-broker-secret'));
  assert.equal(JSON.parse(calls[1].body).expected_version, 2);
});

test('vault handle cleared locally even if server lock response is lost', async () => {
  const { calls, client } = fixture([{ vault_session: 'a'.repeat(43) }, new Error('Connection lost'), { entries: [] }]);
  await client.vaultUnlock('test-only master password');
  await assert.rejects(client.vaultLock());
  await client.vaultEntries();
  assert.ok(!calls[2].headers['X-Vault-Session']);
});

test('password rotation replaces the unlock session on subsequent secret requests', async () => {
  const { calls, client } = fixture([{ vault_session: 'a'.repeat(43) }, { vault_session: 'b'.repeat(43) }, { secret: { password: 'test-only' } }]);
  await client.vaultUnlock('test-only master password');
  await client.vaultChangePassword('test-only master password', 'another test master password');
  await client.vaultReveal('demo', '7');
  assert.equal(calls[2].headers['X-Vault-Session'], 'b'.repeat(43));
  assert.equal(calls[2].method, 'POST');
  assert.equal(calls[2].headers['X-CSRF-Token'], 'test-csrf-token');
});

test('expiry status removes the browser session without extending it', async () => {
  const { calls, client } = fixture([{ vault_session: 'a'.repeat(43) }, { configured: true, locked: true }, { entries: [] }]);
  await client.vaultUnlock('test-only master password');
  await client.vaultStatus();
  await client.vaultEntries();
  assert.ok(!calls[2].headers['X-Vault-Session']);
});

test('backend vault lock errors clear the local handle and preserve the error code', async () => {
  const { calls, client } = fixture([{ vault_session: 'a'.repeat(43) }, { error: { code: 'VAULT_LOCKED', message: 'Unlock first' } }, { entries: [] }]);
  await client.vaultUnlock('test-only master password');
  await assert.rejects(client.vaultReveal('demo', '7'), error => error.code === 'VAULT_LOCKED');
  await client.vaultEntries();
  assert.ok(!calls[2].headers['X-Vault-Session']);
});

test('cross-origin frontend adapter URLs are rejected before any request', async () => {
  const client = createCTraderClient({ endpoint: 'https://untrusted.example/adapter.php', csrfToken: 'test-csrf-token' });
  await assert.rejects(client.accounts(), /same-origin/);
});

test('delete sends a version and CSRF header with no secret body', async () => {
  const { calls, client } = fixture([{ deleted: true }]);
  await client.vaultDelete('demo', '7', 3);
  assert.equal(calls[0].method, 'DELETE');
  assert.equal(calls[0].headers['X-CSRF-Token'], 'test-csrf-token');
  assert.equal(new URL(calls[0].url).searchParams.get('expected_version'), '3');
  assert.ok(!calls[0].body);
});
