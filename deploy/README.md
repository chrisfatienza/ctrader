# AlmaLinux 10 + Virtualmin deployment

Target public origin: **https://www.ctrader.nexsights.co**. This guide adds a private API service and a callback proxy to the existing Virtualmin website. It does not replace the website or change its existing PHP routes.

## 1. Prepare the approved cTrader application

Register your app at [openapi.ctrader.com](https://openapi.ctrader.com/) and wait for Spotware approval. Add this exact redirect URI to the approved app:

```text
https://www.ctrader.nexsights.co/oauth/callback
```

Record its client ID and client secret **locally on the server**. Your cTrader account email is used on the consent screen; the connector does not need an email or password setting. During initial validation select an IC Markets demo account. Demo and live use different API endpoints and separate connector storage.

## 2. Prepare service files

Run on the intended AlmaLinux 10 host, as root:

```bash
dnf install -y git
git clone https://github.com/chrisfatienza/ctrader.git /root/ctrader-setup
cd /root/ctrader-setup
bash deploy/install-almalinux10.sh
```

The installer refuses to overwrite an existing `/opt/nexsights/ctrader` or `/etc/nexsights-ctrader.env`. It installs dependencies, clones the application, creates a dedicated service user and private data directory, generates local keys, and installs a systemd unit. It leaves the service stopped for configuration. It does not change DNS, certificates, Apache, firewalld, or SELinux.

Edit `/etc/nexsights-ctrader.env` as root. Set `CTRADER_CLIENT_ID` and `CTRADER_CLIENT_SECRET`. Preserve the generated `CONNECTOR_API_KEY` and `TOKEN_ENCRYPTION_KEY`. Keep these initial values:

```dotenv
PUBLIC_BASE_URL=https://www.ctrader.nexsights.co
CTRADER_ENV=demo
CTRADER_SCOPE=accounts
ENABLE_TRADING=false
ALLOW_LIVE_TRADING=false
DATA_DIR=/var/lib/nexsights-ctrader
```

Do not commit the environment file. Keep it `root:root`, mode `0600`; systemd reads it before starting the service user. Do not store it or the SQLite data directory under `public_html`.

## 3. Check DNS, certificate, and port

In DNS, the requested hostname must resolve to this Virtualmin server. If an AAAA record exists, its IPv6 route must also reach the intended website. Configure the existing virtual server to answer for `www.ctrader.nexsights.co` and issue a certificate covering that exact hostname.

**`*.nexsights.co` does not cover `www.ctrader.nexsights.co`.** Use an explicit certificate name, a certificate also covering the bare `ctrader.nexsights.co` if used, or an appropriately issued `*.ctrader.nexsights.co` certificate. Keep redirects consistent with the exact registered OAuth callback hostname.

Check for a port conflict before starting:

```bash
ss -lntp 'sport = :18090'
```

The API binds to `127.0.0.1:18090`. Keep that port private. The service needs outbound HTTPS on 443 for token exchange and outbound WSS/TLS on 5036 to `demo.ctraderapi.com` or `live.ctraderapi.com`. Do not pin cTrader's changing endpoint IPs.

## 4. Add only the OAuth proxy to Apache

In Virtualmin, open the website's existing **HTTPS** Apache virtual host configuration. Add the directives in [apache-virtualmin.conf.example](apache-virtualmin.conf.example) inside that vhost. Confirm `proxy_module`, `proxy_http_module`, and `setenvif_module` are loaded. Preserve the existing DocumentRoot, PHP-FPM handler, TLS settings, and website routing. If there is a catch-all proxy, place the specific `/oauth/` mapping first.

Configure OAuth access logging as described in the snippet: callbacks and tickets must be excluded from the default query-bearing access log and written to a sanitized `%U` log. Also check any upstream CDN/proxy logging policy for these paths. Do not enable Uvicorn access logging or HTTP client debug logging, as authorization exchanges can carry secrets in URLs.

Check and reload Apache after editing:

```bash
httpd -t
systemctl reload httpd
```

## 5. Permit the local proxy with SELinux

Keep SELinux enforcing. If local proxy requests are denied, inspect the active port labeling and AVCs first:

```bash
dnf install -y policycoreutils-python-utils
semanage port -l
getsebool httpd_can_network_relay
ausearch -m AVC -ts recent
```

If TCP 18090 is unassigned, label it for HTTP proxy use and enable the standard reverse-proxy Boolean:

```bash
semanage port -a -t http_port_t -p tcp 18090
setsebool -P httpd_can_network_relay 1
```

If that port already belongs to another policy type, inspect the conflict before changing it. The Boolean affects the HTTP service domain, so apply it according to the host's policy. For PHP-FPM cURL access, check that its process domain and target port labeling also permit the connection; investigate remaining AVCs instead of disabling SELinux. If `open_basedir` is enabled for this website, include its private integration directory.

## 6. Start and authorize

```bash
systemctl enable --now nexsights-ctrader
systemctl status nexsights-ctrader --no-pager
curl --fail http://127.0.0.1:18090/healthz
/opt/nexsights/ctrader/.venv/bin/python /opt/nexsights/ctrader/scripts/authorize.py --env-file /etc/nexsights-ctrader.env
```

Open the printed one-use link in the browser within 60 seconds, sign in to the intended cTrader ID, and approve the IC Markets account. Return to the same browser session for the callback. The production browser cookie requires HTTPS. Authorization code exchange happens promptly on the server and the code is never displayed in the page response.

After consent, use the PHP backend or a private REST client to list accounts. Record the correct `ctidTraderAccountId`, confirm `brokerName` through the summary endpoint, and set `ALLOWED_ACCOUNT_IDS` to the accounts this application should use. Restart the service after changing the environment file.

## 7. Connect the existing PHP web system

Keep `NexCTrader.php` and a copy of `config.example.php` in a private directory owned by this website's PHP-FPM user, outside `public_html`. For example, under `/home/YOUR_VIRTUALMIN_USER/private/`. Set the configuration's `api_key` to the connector key and `owner_user_id` to the owner's real ID in the existing web application. Restrict the config to mode `0600` for that FPM user; do not make the service's entire environment file readable to PHP.

Copy `ctrader-api.php` to an application route such as `public_html/integrations/ctrader-api.php`. Set these website-specific PHP-FPM environment variables, or replace the two `getenv` lookups with fixed absolute paths:

```text
NEXCTRADER_CONFIG_FILE=/home/YOUR_VIRTUALMIN_USER/private/ctrader-config.php
NEXCTRADER_CLIENT_FILE=/home/YOUR_VIRTUALMIN_USER/private/NexCTrader.php
```

Use Virtualmin's PHP-FPM configuration for this website to retain those settings. Restart/reload its actual FPM service after changes. Ensure the PHP cURL extension is installed for the PHP version used by this website.

Adapt the adapter's session field checks to the existing app: owner `user_id`, boolean `is_admin`, and `csrf_token`. Without that mapping, requests intentionally return 403. This is a single-owner connector; never remove the owner check to share the same API key across customer accounts.

Use `examples/web-client.js` from your authenticated frontend, supplying the existing app's CSRF token. Read account, position, and symbol information first. Quotes are available as snapshots through the sample adapter; the private SSE endpoint is available for a backend streaming proxy if the existing app needs streaming. The included PHP adapter does not proxy SSE or history yet.

The optional **Accounts & secret vault** page adds the full granted-account selector, encrypted credential mapping, master-password controls, and recent vault activity. Copy its PHP/JS/CSS files alongside the adapter following [the account-vault guide](../docs/account-vault.md). Update the private PHP helper at the same time. Its master password is created in the authenticated web page; it is not added to the service environment or GitHub. Stored account passwords are reference secrets and are not used to replace cTrader OAuth.

## 8. Validate optional trading in demo

Change the scope to `trading`, set the explicit internal account allowlist, and enable trading in the service configuration. Restart, then start a new consent session. Use a broker-valid demo symbol and quantity; verify a single confirmed intent creates only one instruction when the same idempotency key is sent again. Confirm actual fills and closes in cTrader, including commissions, money scaling, and position state. Try a rejected order and a disconnected client before authorizing real funds.

Live trading is separately gated. For a live deployment use another service configuration, another `DATA_DIR`, the live environment, and deliberate live enablement. A database already bound to demo refuses an in-place change to live. Do not run multiple workers against a data directory. If demo and live must run simultaneously, create separate service instances and loopback ports, then update their individual callback URLs and PHP routing as appropriate.

## Update and recovery

Stop the service before an update. Back up the environment file and database together, preserving the original encryption key and all operation records. Deploy a reviewed commit with a fast-forward update, install its dependencies, run its tests, and restart. Never use an automatic hard reset against local server edits. A rollback must keep the latest operation records; restoring an old database can remove duplicate suppression for trades placed after that backup.

Inspect service failures with:

```bash
journalctl -u nexsights-ctrader -n 100 --no-pager
```

A health response proves process liveness. It does not prove cTrader consent, IC Markets connectivity, current quotes, or trading permission. `TOKEN_EXCHANGE_FAILED` calls for a new authorization flow after checking app approval and redirect URI. `ACCOUNT_NOT_GRANTED` calls for checking the internal account ID, consent, environment, and allowlist. For an `unknown` trade, reconcile positions and deal history through cTrader before attempting a new intent.

Official host references: [AlmaLinux 10 / Python 3.12](https://wiki.almalinux.org/release-notes/10.0.html), [Virtualmin proxy support](https://www.virtualmin.com/docs/development/api-programs/create-proxy/), [SELinux HTTP reverse-proxy Boolean](https://docs.redhat.com/en/documentation/red_hat_enterprise_linux/7/html/selinux_users_and_administrators_guide/sect-managing_confined_services-the_apache_http_server-booleans).
