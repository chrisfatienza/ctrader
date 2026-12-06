import { createCTraderClient } from './web-client.js';

const el = id => document.getElementById(id);
const client = createCTraderClient({
  endpoint: new URL('./ctrader-api.php', window.location.href).pathname,
  csrfToken: document.querySelector('meta[name="csrf-token"]').content,
});
const keyOf = account => JSON.stringify([account.environment, account.account_id]);
let accounts = [], entries = [], selectedKey = '', vault = { configured: false, locked: true }, revealTimer;
let credentialRevision = 0, formVersion = 0;

function notice(message, error = false) {
  el('notice').textContent = message;
  el('notice').classList.toggle('error', error);
}

function currentAccount() { return accounts.find(account => keyOf(account) === selectedKey); }
function currentEntry() {
  const account = currentAccount();
  return account && entries.find(entry => keyOf(entry) === keyOf(account));
}

function clearCredentials() {
  credentialRevision += 1;
  clearTimeout(revealTimer);
  el('secret-form').reset();
  el('secret-password').type = 'password';
  el('show-password').textContent = 'Show password';
  el('show-password').setAttribute('aria-pressed', 'false');
}

function selectAccount(key) {
  const changed = key !== selectedKey;
  if (changed) clearCredentials();
  selectedKey = key;
  if (changed) formVersion = currentEntry()?.version || 0;
  el('account-selector').value = key;
  renderMapping();
  for (const card of el('account-list').children) card.classList.toggle('active', card.dataset.key === key);
}

function renderAccounts() {
  const filter = el('environment-filter').value;
  const query = el('account-search').value.trim().toLowerCase();
  const visible = accounts.filter(account => (filter === 'all' || account.environment === filter)
    && `${account.account_id} ${account.trader_login || ''}`.toLowerCase().includes(query));
  el('account-selector').replaceChildren();
  el('account-list').replaceChildren();
  for (const account of visible) {
    const key = keyOf(account);
    const title = `${account.trader_login || account.account_id} · ${account.environment.toUpperCase()}`;
    const option = document.createElement('option');
    option.value = key; option.textContent = title;
    el('account-selector').append(option);
    const card = document.createElement('button');
    card.type = 'button'; card.className = 'account-card'; card.dataset.key = key;
    const heading = document.createElement('strong'); heading.textContent = title;
    const details = document.createElement('small');
    const mapped = entries.some(entry => keyOf(entry) === key);
    details.textContent = `ID ${account.account_id} · ${mapped ? 'Secret saved' : 'No saved secret'} · ${account.local_only
      ? 'Saved mapping; not in current grant' : account.available_for_operations ? 'Available in this connector' : 'Outside active environment or allowlist'}`;
    card.append(heading, details);
    card.addEventListener('click', () => selectAccount(key));
    el('account-list').append(card);
  }
  if (!visible.length) {
    const option = document.createElement('option'); option.textContent = 'No matching accounts'; option.value = '';
    el('account-selector').append(option);
  }
  selectAccount(visible.some(a => keyOf(a) === selectedKey) ? selectedKey : (visible[0] ? keyOf(visible[0]) : ''));
}

function renderMapping() {
  const account = currentAccount(), entry = currentEntry();
  el('secret-fields').disabled = vault.locked || !account;
  el('save-secret').disabled = vault.locked || !account || account.local_only === true;
  el('reveal-secret').disabled = vault.locked || !entry;
  el('delete-secret').disabled = vault.locked || !entry;
  el('mapping-badge').textContent = account ? (entry ? `Saved · version ${entry.version}` : 'No saved secret') : 'No account';
  el('mapping-context').textContent = account ? `${account.environment.toUpperCase()} · account ${account.trader_login || account.account_id} · internal ID ${account.account_id}` : 'Select an account.';
  el('account-detail').textContent = account ? `Account ID ${account.account_id}; ${account.available_for_operations ? 'available for configured operations' : 'not enabled for operations by this connector'}.` : '';
}

function renderVault() {
  el('vault-badge').textContent = vault.locked ? 'Vault locked' : 'Vault unlocked';
  el('vault-badge').classList.toggle('open', !vault.locked);
  el('master-confirm-label').hidden = vault.configured;
  el('master-confirm').required = !vault.configured;
  el('master-submit').textContent = vault.configured ? 'Unlock vault' : 'Create vault';
  el('master-form').hidden = !vault.locked;
  el('lock').disabled = vault.locked;
  el('password-change-panel').hidden = vault.locked;
  el('master-description').textContent = vault.configured ? 'Enter your separate vault master password.'
    : 'Create a unique passphrase of at least 14 characters. Keep a secure copy; there is no reset or recovery key.';
  renderMapping();
}

async function updateStatus() {
  const wasUnlocked = !vault.locked;
  vault = await client.vaultStatus();
  if (vault.locked && wasUnlocked) {
    clearCredentials();
    notice('Vault session locked or expired. Unlock it again to access saved secrets.');
  }
  renderVault();
}

async function refreshAudit() {
  const result = await client.vaultAudit();
  el('audit-list').replaceChildren();
  for (const event of result.events) {
    const row = document.createElement('tr');
    for (const value of [new Date(event.timestamp * 1000).toLocaleString(), event.action.replaceAll('_', ' '),
      event.account_id ? `${event.environment} / ${event.account_id}` : 'Vault', event.success ? 'Success' : 'Denied']) {
      const cell = document.createElement('td'); cell.textContent = value; row.append(cell);
    }
    el('audit-list').append(row);
  }
}

async function refreshAccounts() {
  const [catalogResult, entryResult] = await Promise.allSettled([client.accountCatalog(), client.vaultEntries()]);
  if (entryResult.status === 'rejected') throw entryResult.reason;
  entries = entryResult.value.entries;
  accounts = catalogResult.status === 'fulfilled' ? catalogResult.value.accounts : [];
  for (const entry of entries) {
    if (!accounts.some(account => keyOf(account) === keyOf(entry))) {
      accounts.push({ account_id: entry.account_id, environment: entry.environment, local_only: true, available_for_operations: false });
    }
  }
  renderAccounts();
  if (catalogResult.status === 'rejected') {
    notice(`cTrader account discovery is unavailable: ${catalogResult.reason.message} Saved vault mappings remain accessible.`, true);
  } else {
    notice(`Loaded ${catalogResult.value.accounts.length} authorized account(s). Select an account to view its mapping.`);
  }
}

function action(button, handler) {
  return async event => {
    event?.preventDefault();
    const trigger = el(button);
    if (trigger.disabled) return;
    trigger.disabled = true;
    try { await handler(); }
    catch (error) {
      notice(error.message, true);
      if (error.code === 'VAULT_LOCKED') { vault.locked = true; clearCredentials(); }
    } finally { trigger.disabled = false; renderVault(); }
  };
}

el('master-form').addEventListener('submit', action('master-submit', async () => {
  const password = el('master-password').value;
  try {
    if (!vault.configured && password !== el('master-confirm').value) throw new Error('The master passwords do not match.');
    if (vault.configured) await client.vaultUnlock(password); else await client.vaultSetup(password);
    el('master-form').reset();
    await updateStatus();
    clearCredentials();
    await refreshAccounts();
    formVersion = currentEntry()?.version || 0;
    notice('Vault unlocked. Select an account to save or load its secret.');
    await refreshAudit();
  } finally { el('master-form').reset(); }
}));

el('password-change-form').addEventListener('submit', action('change-password', async () => {
  try {
    if (el('new-master').value !== el('confirm-new-master').value) throw new Error('The new master passwords do not match.');
    await client.vaultChangePassword(el('current-master').value, el('new-master').value);
    el('password-change-form').reset();
    clearCredentials();
    await updateStatus();
    await refreshAccounts();
    formVersion = currentEntry()?.version || 0;
    await refreshAudit();
    notice('Master password changed. Vault records were re-encrypted and earlier unlock sessions invalidated.');
  } finally { el('password-change-form').reset(); }
}));

el('secret-form').addEventListener('input', () => { credentialRevision += 1; });
el('secret-form').addEventListener('submit', action('save-secret', async () => {
  const account = currentAccount(), key = selectedKey, revision = credentialRevision;
  if (!account) throw new Error('Select an account first.');
  const saved = await client.vaultSave(account.environment, account.account_id, {
    expected_version: formVersion,
    label: el('secret-label').value,
    username: el('secret-username').value,
    password: el('secret-password').value,
    server: el('secret-server').value,
    notes: el('secret-notes').value,
  });
  if (selectedKey === key && revision === credentialRevision) { clearCredentials(); formVersion = saved.version; }
  await refreshAccounts();
  await refreshAudit();
  notice(`Encrypted secret saved for ${account.environment} account ${account.account_id}.`);
}));

el('reveal-secret').addEventListener('click', action('reveal-secret', async () => {
  const account = currentAccount(), key = selectedKey, revision = credentialRevision;
  if (!account) return;
  const result = await client.vaultReveal(account.environment, account.account_id);
  // An account switch, typing, or lock during the request must not populate another account's form.
  if (selectedKey !== key || credentialRevision !== revision || vault.locked) return;
  const entry = entries.find(value => keyOf(value) === key);
  if (entry) entry.version = result.version;
  formVersion = result.version;
  el('secret-label').value = result.secret.label || '';
  el('secret-username').value = result.secret.username || '';
  el('secret-password').value = result.secret.password;
  el('secret-password').type = 'password';
  el('secret-server').value = result.secret.server || '';
  el('secret-notes').value = result.secret.notes || '';
  el('show-password').textContent = 'Show password';
  el('show-password').setAttribute('aria-pressed', 'false');
  credentialRevision += 1;
  const loadedPassword = result.secret.password;
  clearTimeout(revealTimer);
  revealTimer = setTimeout(() => {
    if (selectedKey === key && el('secret-password').value === loadedPassword) {
      el('secret-password').value = '';
      el('secret-password').type = 'password';
      el('show-password').textContent = 'Show password';
      el('show-password').setAttribute('aria-pressed', 'false');
      credentialRevision += 1;
    }
  }, 30000);
  renderMapping();
  notice(`Saved credential loaded for ${account.environment} account ${account.account_id}. Password stays masked until you choose Show password.`);
  await refreshAudit();
}));

el('show-password').addEventListener('click', () => {
  const show = el('secret-password').type === 'password';
  el('secret-password').type = show ? 'text' : 'password';
  el('show-password').textContent = show ? 'Hide password' : 'Show password';
  el('show-password').setAttribute('aria-pressed', String(show));
});

el('delete-secret').addEventListener('click', action('delete-secret', async () => {
  const account = currentAccount(), entry = currentEntry(), key = selectedKey;
  if (!account || !entry) return;
  await client.vaultDelete(account.environment, account.account_id, entry.version);
  if (selectedKey === key) { clearCredentials(); formVersion = 0; }
  await refreshAccounts(); await refreshAudit();
  notice(`Saved secret deleted for ${account.environment} account ${account.account_id}.`);
}));

el('lock').addEventListener('click', action('lock', async () => {
  try {
    await client.vaultLock();
    notice('Vault locked. All unlock sessions were invalidated.');
    await refreshAudit();
  } finally {
    vault.locked = true;
    clearCredentials();
    el('password-change-form').reset();
    renderVault();
  }
}));

el('account-selector').addEventListener('change', () => selectAccount(el('account-selector').value));
el('environment-filter').addEventListener('change', renderAccounts);
el('account-search').addEventListener('input', renderAccounts);
el('refresh').addEventListener('click', action('refresh', async () => {
  await refreshAccounts(); await updateStatus();
}));
el('refresh-audit').addEventListener('click', action('refresh-audit', refreshAudit));
el('connect').addEventListener('click', action('connect', async () => {
  clearCredentials();
  await client.connect();
}));

Promise.all([updateStatus(), refreshAccounts(), refreshAudit()]).catch(error => notice(error.message, true));
setInterval(() => updateStatus().catch(() => {}), 15000);
