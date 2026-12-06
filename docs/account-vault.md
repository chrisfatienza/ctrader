# Account selection and master-password vault

The account catalog lists **accounts explicitly authorized to this Open API application through cTrader consent**. It cannot enumerate every account at IC Markets or discover unapproved accounts from an email, username, or account password. To add another owned account, choose **Connect cTrader** and grant that account on the official consent screen.

The selector shows the displayed login, internal `ctidTraderAccountId`, demo/live environment, configured operating eligibility, and whether an encrypted secret is mapped. Listing an account or saving its password does not change trading permissions, the active connector environment, or the server allowlist. Trading continues to identify its account explicitly in each API request.

## Install the page in the existing Virtualmin website

Update the Python service and the private `NexCTrader.php` helper, then copy these files into the website's authenticated integration directory:

| Repository file | Example destination relative to `public_html` |
| --- | --- |
| `examples/php/ctrader-api.php` | `integrations/ctrader-api.php` |
| `examples/php/accounts-vault.php` | `integrations/accounts-vault.php` |
| `examples/php/accounts-vault.js` | `integrations/accounts-vault.js` |
| `examples/php/accounts-vault.css` | `integrations/accounts-vault.css` |
| `examples/web-client.js` | `integrations/web-client.js` |

Both PHP entry points use the same existing owner session and private configuration as described in [the deployment guide](../deploy/README.md). Set `NEXCTRADER_CONFIG_FILE`, `NEXCTRADER_CLIENT_FILE`, and the exact `owner_user_id`, and map `user_id`, boolean `is_admin`, and `csrf_token` to the application's actual session fields. A fresh standalone PHP page without that login integration will return 403. Keep the private configuration and helper outside `public_html`; do not move the connector key into browser JavaScript.

For this target, the page URL after installation is:

```text
https://www.ctrader.nexsights.co/integrations/accounts-vault.php
```

The service creates additive `vault_*` SQLite tables on startup. Existing OAuth tokens and persistent trade operation records are preserved. Keep the current `DATA_DIR` and `TOKEN_ENCRYPTION_KEY`; do not reset storage when deploying this update. Update the helper and adapter together so the PHP backend forwards `X-Vault-Session`. Reload the website's FPM service if required by its OPcache/configuration settings.

## Use the vault

1. Open the page after signing in as the configured owner. Connect cTrader if its authorized accounts are not yet available.
2. Create a unique master passphrase of **at least 14 characters** and keep a secure copy. There is no recovery key, password reset, or administrator bypass for this vault.
3. Select an account and enter the credential label, username/login, password or secret, optional broker-server reference, and notes. Save the encrypted mapping.
4. To inspect an existing mapping, unlock the vault and choose **Load saved secret**. The loaded password stays masked until **Show password** is chosen. Its loaded value clears after 30 seconds; changing account or locking clears the form immediately.
5. Use **Lock vault** when finished. Integrate `vaultLock()` into the existing app's logout path as well as invalidating its PHP session.

For example, the optional server reference can contain `ICMarketsSC-cTrader04`. It is a label for your stored credential, not a replacement for the internal account ID.

There is one stored credential record per `(demo/live environment, internal account ID)` in this deployment. Saving replaces the complete record and requires its expected version; stale versions are rejected. Unlock and reload the mapping after a conflict. An account removed from the current grant can still appear as a **saved mapping** for owner-authorized reveal/deletion. Creating or replacing a mapping requires the account to be in the current OAuth grant.

The vault belongs to this connector deployment. Separate demo/live connector instances use separate data directories and vaults; their master passwords and mappings are not automatically shared. The catalog can display both types in one instance, while operations still use only that instance's configured environment.

## API

All routes require the server-side connector bearer key. Keep that key on the PHP/backend server. Master passwords and saved values travel in request bodies, never URLs.

| Method | Path | Additional requirement / result |
| --- | --- | --- |
| GET | `/api/v1/accounts/catalog?refresh=true` | Full granted account list with availability and mapping metadata |
| GET | `/api/v1/vault/status` | Optional vault session; reports configured/locked state without extending idle expiry |
| POST | `/api/v1/vault/setup` | `{ "master_password": "..." }`; creates once and returns a temporary session |
| POST | `/api/v1/vault/unlock` | `{ "master_password": "..." }`; returns a temporary session |
| POST | `/api/v1/vault/lock` | Invalidates all owner vault sessions |
| POST | `/api/v1/vault/password` | Valid vault session plus `current_password` and `new_password` |
| GET | `/api/v1/vault/entries` | Account/environment/version/timestamps only; no credential values |
| GET | `/api/v1/vault/audit?limit=50` | Action history without secret values |
| PUT | `/api/v1/vault/accounts/{environment}/{account_id}` | Valid vault session and an OAuth-granted account; full record plus `expected_version` |
| POST | `/api/v1/vault/accounts/{environment}/{account_id}/reveal` | Valid vault session; explicitly returns the decrypted record |
| DELETE | `/api/v1/vault/accounts/{environment}/{account_id}?expected_version=1` | Valid vault session and matching current version |

Supply the unlock response's `vault_session` in the **`X-Vault-Session` header** for secret operations. Browser code keeps this handle only in memory, with no local/session storage. The PHP adapter also requires the owner login and CSRF token for POST, PUT, and DELETE. Refreshing the browser loses its local unlock handle; the service removes abandoned sessions when they expire. Each response uses `Cache-Control: no-store`.

Sample mapping body, with illustrative values:

```json
{
  "expected_version": 0,
  "label": "IC Markets account credential",
  "username": "YOUR_ACCOUNT_LOGIN",
  "password": "YOUR_SECRET_VALUE",
  "server": "ICMarketsSC-cTrader04",
  "notes": ""
}
```

Version zero means create only. A successful write returns the new version without echoing credential values. Reveal is the only vault route that returns the stored username, password, label, server reference, or notes.

## Encryption and session behavior

The master password derives a wrapping key with **Argon2id: 64 MiB memory, 3 passes, 4 lanes**, using a fresh 16-byte salt. That wrapping key protects a random 256-bit data-encryption key. Every credential record uses **AES-256-GCM**, a fresh 96-bit nonce, and associated data binding it to the deployment, environment, internal account ID, and record version. Moving ciphertext to another mapping fails integrity verification. The master password is not stored in the database or environment file.

Unlock sessions hold the data key in server memory and expire after **10 minutes without secret activity** or **one hour total**. Status polling does not extend them. The service periodically removes expired keys; locks, password changes, shutdown, and a completed OAuth account reconnection invalidate sessions. Python does not guarantee complete memory zeroization, and this is server-side encryption rather than a zero-knowledge client-side vault.

Password changes require both a valid unlock session and the current master password. They generate a new data key and re-encrypt every record atomically before replacing the wrapped key. A failed integrity check aborts the transaction. All previous sessions are invalidated and record versions increment. Earlier backups remain protected by their earlier master password; password rotation cannot revoke access to an already copied old backup.

Five incorrect master-password attempts trigger a durable one-minute cooldown. Further failures increase it up to fifteen minutes. Password derivation is limited to one concurrent operation; active in-memory unlock sessions are bounded to four. The deployment supports up to 1,000 mapped records. Audit rows record setup, unlock/denial, lock, save, reveal, delete, integrity failure, and master-password change. This SQLite history is operational history, not tamper-proof external auditing.

Keep HTTPS enabled, retain the database and service environment backups, and keep a separately protected record of the master password. A compromised running application server could intercept passwords or access keys while unlocked; disk encryption does not remove that risk. The vault never automatically sends stored account passwords to cTrader. Broker access still follows the supported OAuth flow, independently of whether the reference vault is locked.

References: [cTrader authentication](https://help.ctrader.com/open-api/account-authentication/), [cryptography Argon2id](https://cryptography.io/en/50.0.0/hazmat/primitives/key-derivation-functions/), [cryptography authenticated encryption](https://cryptography.io/en/50.0.0/hazmat/primitives/aead/).
