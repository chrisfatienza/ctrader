// Load this from your existing authenticated application. No broker/API secrets belong here.
// Your app supplies its own CSRF token and the PHP owner/session mapping.
export function createCTraderClient({ endpoint = '/integrations/ctrader-api.php', csrfToken }) {
  let vaultSession = null; // Memory only. Never persist master passwords or vault sessions in browser storage.
  async function request(resource, params = {}, { method = 'GET', body, idempotencyKey } = {}) {
    const url = new URL(endpoint, window.location.origin);
    if (url.origin !== window.location.origin) throw new Error('Use a same-origin web application endpoint');
    url.search = new URLSearchParams({ resource, ...params }).toString();
    const headers = { Accept: 'application/json' };
    if (method !== 'GET') headers['X-CSRF-Token'] = csrfToken;
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (idempotencyKey) headers['Idempotency-Key'] = idempotencyKey;
    if (vaultSession && resource.startsWith('vault_')) headers['X-Vault-Session'] = vaultSession;
    const response = await fetch(url, {
      method, headers, credentials: 'same-origin', cache: 'no-store',
      ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
    });
    const data = await response.json();
    if (!response.ok) {
      if (data.error?.code === 'VAULT_LOCKED') vaultSession = null;
      const error = new Error(data.error?.message || (typeof data.error === 'string' ? data.error : 'Request failed'));
      error.code = data.error?.code;
      throw error;
    }
    return data;
  }
  return {
    accounts: () => request('accounts'),
    accountCatalog: () => request('account_catalog'),
    status: () => request('status'),
    summary: accountId => request('summary', { account_id: accountId }),
    positionsAndOrders: accountId => request('state', { account_id: accountId }),
    symbols: accountId => request('symbols', { account_id: accountId }),
    quote: (accountId, symbolId) => request('quote', { account_id: accountId, symbol_id: symbolId }),
    pnl: accountId => request('pnl', { account_id: accountId }),
    connect: async () => {
      const session = await request('connect', {}, { method: 'POST' });
      window.location.assign(session.connect_url);
    },
    // Generate ONE key with crypto.randomUUID() per user-confirmed intent and retain it
    // with the original body. Reuse that same key after a timeout. Never auto-resubmit.
    marketOrder: (accountId, order, idempotencyKey) => {
      if (!idempotencyKey) throw new Error('A persistent idempotency key is required');
      return request('market_order', { account_id: accountId }, { method: 'POST', body: order, idempotencyKey });
    },
    closePosition: (accountId, positionId, units, idempotencyKey) => {
      if (!idempotencyKey) throw new Error('A persistent idempotency key is required');
      return request('close_position', { account_id: accountId, position_id: positionId },
        { method: 'POST', body: { units }, idempotencyKey });
    },
    operation: operationId => request('operation', { operation_id: operationId }),
    vaultStatus: async () => {
      const status = await request('vault_status');
      if (status.locked) vaultSession = null;
      return status;
    },
    vaultEntries: () => request('vault_entries'),
    vaultAudit: () => request('vault_audit'),
    vaultSetup: async masterPassword => {
      const result = await request('vault_setup', {}, { method: 'POST', body: { master_password: masterPassword } });
      vaultSession = result.vault_session;
      return { idle_timeout_seconds: result.idle_timeout_seconds };
    },
    vaultUnlock: async masterPassword => {
      const result = await request('vault_unlock', {}, { method: 'POST', body: { master_password: masterPassword } });
      vaultSession = result.vault_session;
      return { idle_timeout_seconds: result.idle_timeout_seconds };
    },
    vaultLock: async () => {
      try { return await request('vault_lock', {}, { method: 'POST' }); }
      finally { vaultSession = null; }
    },
    vaultChangePassword: async (currentPassword, newPassword) => {
      const result = await request('vault_password', {}, { method: 'POST',
        body: { current_password: currentPassword, new_password: newPassword } });
      vaultSession = result.vault_session;
      return { idle_timeout_seconds: result.idle_timeout_seconds };
    },
    vaultSave: (environment, accountId, entry) => request('vault_secret',
      { environment, account_id: accountId }, { method: 'PUT', body: entry }),
    vaultReveal: (environment, accountId) => request('vault_reveal',
      { environment, account_id: accountId }, { method: 'POST' }),
    vaultDelete: (environment, accountId, expectedVersion) => request('vault_secret',
      { environment, account_id: accountId, expected_version: expectedVersion }, { method: 'DELETE' }),
  };
}
