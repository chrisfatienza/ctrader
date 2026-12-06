<?php
declare(strict_types=1);

// Integration example, not a replacement login system. Install behind your existing app login.
// Set NEXCTRADER_CONFIG_FILE and NEXCTRADER_CLIENT_FILE in this website's PHP-FPM pool,
// or replace these two getenv calls with fixed absolute paths outside public_html.
session_start();
header('Content-Type: application/json');
header('Cache-Control: no-store');
header('X-Content-Type-Options: nosniff');

function fail(int $status, string $message): never
{
    http_response_code($status);
    echo json_encode(['error' => $message], JSON_THROW_ON_ERROR);
    exit;
}

$configFile = getenv('NEXCTRADER_CONFIG_FILE');
$clientFile = getenv('NEXCTRADER_CLIENT_FILE');
if (!$configFile || !$clientFile || !is_readable($configFile) || !is_readable($clientFile)) {
    fail(503, 'cTrader integration is not configured.');
}
$config = require $configFile;
require_once $clientFile;

// Adapt these session fields to your app. Fail closed until the owner mapping is explicit.
if (empty($config['owner_user_id']) || empty($_SESSION['user_id']) ||
    ($_SESSION['is_admin'] ?? false) !== true ||
    !hash_equals((string) $config['owner_user_id'], (string) $_SESSION['user_id'])) {
    fail(403, 'The authenticated account owner is required.');
}

$method = $_SERVER['REQUEST_METHOD'];
if (!in_array($method, ['GET', 'POST'], true)) {
    fail(405, 'Unsupported method.');
}
if ($method === 'POST') {
    $csrf = $_SERVER['HTTP_X_CSRF_TOKEN'] ?? '';
    if (empty($_SESSION['csrf_token']) || !hash_equals((string) $_SESSION['csrf_token'], $csrf)) {
        fail(403, 'Invalid CSRF token.');
    }
}
// Release PHP's session lock before waiting for a broker reply.
session_write_close();

function numericId(string $key): string
{
    $value = $_GET[$key] ?? '';
    if (!is_string($value) || !preg_match('/^[1-9][0-9]{0,18}$/D', $value)) {
        fail(400, 'Invalid identifier.');
    }
    return $value;
}

try {
    $resource = $_GET['resource'] ?? 'accounts';
    $client = new NexCTrader((string) ($config['api_key'] ?? ''));
    if ($resource === 'connect' && $method === 'POST') {
        $result = $client->request('POST', '/api/v1/auth/start');
    } elseif ($resource === 'status' && $method === 'GET') {
        $result = $client->request('GET', '/api/v1/status');
    } elseif ($resource === 'accounts' && $method === 'GET') {
        $result = $client->request('GET', '/api/v1/accounts');
    } elseif ($resource === 'operation' && $method === 'GET') {
        $operation = $_GET['operation_id'] ?? '';
        if (!is_string($operation) || !preg_match('/^[a-f0-9-]{36}$/D', $operation)) {
            fail(400, 'Invalid operation ID.');
        }
        $result = $client->request('GET', '/api/v1/operations/' . $operation);
    } else {
        $account = numericId('account_id');
        $base = '/api/v1/accounts/' . $account;
        if ($method === 'GET' && in_array($resource, ['summary', 'state', 'symbols', 'pnl'], true)) {
            $path = $base . ($resource === 'summary' ? '' : '/' . $resource);
            $result = $client->request('GET', $path);
        } elseif ($method === 'GET' && $resource === 'quote') {
            $result = $client->request('GET', $base . '/quotes/' . numericId('symbol_id'));
        } elseif ($method === 'POST' && in_array($resource, ['market_order', 'close_position'], true)) {
            if ((int) ($_SERVER['CONTENT_LENGTH'] ?? 0) > 8192) {
                fail(413, 'Request body too large.');
            }
            $raw = file_get_contents('php://input', false, null, 0, 8193);
            if ($raw === false || strlen($raw) > 8192) {
                fail(413, 'Request body too large.');
            }
            $body = json_decode($raw, true, 32, JSON_THROW_ON_ERROR | JSON_BIGINT_AS_STRING);
            if (!is_array($body) || array_is_list($body)) {
                fail(400, 'Expected a JSON object.');
            }
            $key = $_SERVER['HTTP_IDEMPOTENCY_KEY'] ?? '';
            $path = $resource === 'market_order' ? $base . '/orders/market'
                : $base . '/positions/' . numericId('position_id') . '/close';
            $result = $client->request('POST', $path, $body, $key);
        } else {
            fail(404, 'Unknown resource or unsupported method.');
        }
    }
    http_response_code($result['status']);
    echo json_encode($result['body'], JSON_THROW_ON_ERROR);
} catch (JsonException | InvalidArgumentException $e) {
    fail(400, 'Invalid request.');
} catch (Throwable $e) {
    // Do not expose PHP paths, connector credentials, or broker response bodies on failure.
    fail(502, 'cTrader response unavailable. Retain the same request key for any trade retry.');
}
