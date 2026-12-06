// Load this from your existing authenticated application. No broker/API secrets belong here.
// Your app supplies its own CSRF token and the PHP owner/session mapping.
export function createCTraderClient({ endpoint = '/integrations/ctrader-api.php', csrfToken }) {
  async function request(resource, params = {}, { method = 'GET', body, idempotencyKey } = {}) {
    const url = new URL(endpoint, window.location.origin);
    if (url.origin !== window.location.origin) throw new Error('Use a same-origin web application endpoint');
    url.search = new URLSearchParams({ resource, ...params }).toString();
    const headers = { Accept: 'application/json' };
    if (method === 'POST') headers['X-CSRF-Token'] = csrfToken;
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (idempotencyKey) headers['Idempotency-Key'] = idempotencyKey;
    const response = await fetch(url, {
      method, headers, credentials: 'same-origin', cache: 'no-store',
      ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error?.message || data.error || 'cTrader request failed');
    return data;
  }
  return {
    accounts: () => request('accounts'),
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
  };
}
