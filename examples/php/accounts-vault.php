<?php
declare(strict_types=1);
session_start();
header('Cache-Control: no-store');
header('Referrer-Policy: no-referrer');
header('X-Content-Type-Options: nosniff');
header("Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'");
$configFile = getenv('NEXCTRADER_CONFIG_FILE');
if (!$configFile || !is_readable($configFile)) {
    http_response_code(503);
    exit('Configure the private cTrader integration before opening this page.');
}
$config = require $configFile;
// Match these fields to the same existing app session used by ctrader-api.php.
if (empty($config['owner_user_id']) || empty($_SESSION['user_id']) ||
    ($_SESSION['is_admin'] ?? false) !== true ||
    !hash_equals((string) $config['owner_user_id'], (string) $_SESSION['user_id'])) {
    http_response_code(403);
    exit('Sign in as the configured account owner in your existing application.');
}
if (empty($_SESSION['csrf_token'])) {
    $_SESSION['csrf_token'] = bin2hex(random_bytes(32));
}
$csrf = htmlspecialchars((string) $_SESSION['csrf_token'], ENT_QUOTES, 'UTF-8');
session_write_close();
?>
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="csrf-token" content="<?= $csrf ?>">
  <title>NexSightS · cTrader Accounts &amp; Vault</title>
  <link rel="stylesheet" href="accounts-vault.css">
  <script type="module" src="accounts-vault.js"></script>
</head>
<body>
<main>
  <header class="topbar">
    <div><p class="brand">NEXSIGHTS / CTRADER</p><h1>Accounts &amp; secret vault</h1>
    <p class="muted">Choose an authorized account and manage its saved credentials.</p></div>
    <div class="actions"><span id="vault-badge" class="badge">Checking vault</span><button id="connect">Connect cTrader</button></div>
  </header>
  <p id="notice" role="status" aria-live="polite">Loading account information…</p>
  <div class="layout">
    <section class="panel account-panel">
      <div class="panel-heading"><h2>cTrader accounts</h2><button id="refresh" class="secondary">Refresh</button></div>
      <p class="muted small">Includes demo and live accounts you have granted to this application.</p>
      <div class="filters">
        <label>Environment<select id="environment-filter"><option value="all">All environments</option><option value="demo">Demo</option><option value="live">Live</option></select></label>
        <label>Find account<input id="account-search" type="search" placeholder="Account number or internal ID"></label>
      </div>
      <label>Selected account<select id="account-selector"><option value="">No accounts loaded</option></select></label>
      <div id="account-list" class="account-list" aria-label="Authorized account list"></div>
      <p id="account-detail" class="muted small"></p>
      <p class="hint">Selecting an account does not enable trading. The connector’s environment and trading allowlist still apply.</p>
    </section>
    <section class="panel">
      <div class="panel-heading"><h2>Master password</h2><button id="lock" class="secondary" disabled>Lock vault</button></div>
      <form id="master-form" autocomplete="off">
        <p id="master-description" class="muted">Checking vault configuration…</p>
        <label>Vault master password<input id="master-password" type="password" minlength="14" maxlength="256" autocomplete="current-password" required></label>
        <label id="master-confirm-label" hidden>Confirm master password<input id="master-confirm" type="password" minlength="14" maxlength="256" autocomplete="new-password"></label>
        <button id="master-submit" type="submit">Unlock vault</button>
      </form>
      <p class="hint">Auto-lock: 10 minutes of vault inactivity, with a one-hour session limit. The master password cannot be recovered.</p>
      <details id="password-change-panel" hidden>
        <summary>Change master password</summary>
        <form id="password-change-form" autocomplete="off">
          <label>Current master password<input id="current-master" type="password" minlength="14" maxlength="256" autocomplete="current-password" required></label>
          <label>New master password<input id="new-master" type="password" minlength="14" maxlength="256" autocomplete="new-password" required></label>
          <label>Confirm new master password<input id="confirm-new-master" type="password" minlength="14" maxlength="256" autocomplete="new-password" required></label>
          <button id="change-password" type="submit">Change password and re-encrypt vault</button>
        </form>
      </details>
    </section>
    <section class="panel secret-panel">
      <div class="panel-heading"><div><h2>Account secret mapping</h2><p id="mapping-context" class="muted small">Select an account.</p></div><span id="mapping-badge" class="badge">No account</span></div>
      <p class="hint">Saved passwords are for your own reference. The cTrader API connection continues to use your approved OAuth grant.</p>
      <form id="secret-form" autocomplete="off">
        <fieldset id="secret-fields" disabled>
          <div class="two-columns"><label>Credential label<input id="secret-label" maxlength="100" value="Account credential"></label><label>Username / login<input id="secret-username" maxlength="254" autocomplete="off"></label></div>
          <div class="two-columns"><label>Account password or secret<input id="secret-password" type="password" maxlength="4096" autocomplete="new-password" required></label><label>Broker server / reference<input id="secret-server" maxlength="200" placeholder="For example: ICMarketsSC-cTrader04"></label></div>
          <label>Notes<textarea id="secret-notes" rows="3" maxlength="1000"></textarea></label>
          <div class="actions"><button id="save-secret" type="submit">Save secret mapping</button><button id="reveal-secret" type="button" class="secondary">Load saved secret</button><button id="show-password" type="button" class="secondary" aria-pressed="false">Show password</button><button id="delete-secret" type="button" class="danger">Delete saved secret</button></div>
        </fieldset>
      </form>
      <p class="muted small">Passwords loaded from the vault are cleared from this form after 30 seconds. Lists and audit events contain no secret values.</p>
    </section>
    <section class="panel audit-panel">
      <div class="panel-heading"><h2>Recent vault activity</h2><button id="refresh-audit" class="secondary">Refresh activity</button></div>
      <div class="table-wrap"><table><thead><tr><th>Time</th><th>Event</th><th>Account</th><th>Result</th></tr></thead><tbody id="audit-list"></tbody></table></div>
    </section>
  </div>
</main>
</body>
</html>
