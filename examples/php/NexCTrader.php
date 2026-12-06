<?php
declare(strict_types=1);

/** Server-side client. Keep this class and its config outside public_html. */
final class NexCTrader
{
    public function __construct(private readonly string $apiKey)
    {
        if (strlen($apiKey) < 32 || str_contains($apiKey, "\r") || str_contains($apiKey, "\n")) {
            throw new RuntimeException('Connector key is not configured.');
        }
    }

    public function request(string $method, string $path, ?array $body = null, ?string $idempotencyKey = null, ?string $vaultSession = null): array
    {
        if (!preg_match('#^/api/v1/[A-Za-z0-9_/?=&.-]+$#D', $path)) {
            throw new InvalidArgumentException('Invalid connector path.');
        }
        $headers = ['Authorization: Bearer ' . $this->apiKey, 'Accept: application/json'];
        if ($body !== null) {
            $headers[] = 'Content-Type: application/json';
        }
        if ($idempotencyKey !== null) {
            if (!preg_match('/^[A-Za-z0-9_-]{16,64}$/D', $idempotencyKey)) {
                throw new InvalidArgumentException('Invalid idempotency key.');
            }
            $headers[] = 'Idempotency-Key: ' . $idempotencyKey;
        }
        if ($vaultSession !== null && $vaultSession !== '') {
            if (!preg_match('/^[A-Za-z0-9_-]{40,128}$/D', $vaultSession)) {
                throw new InvalidArgumentException('Invalid vault session.');
            }
            $headers[] = 'X-Vault-Session: ' . $vaultSession;
        }
        $curl = curl_init('http://127.0.0.1:18090' . $path);
        curl_setopt_array($curl, [
            CURLOPT_RETURNTRANSFER => true,
            CURLOPT_CUSTOMREQUEST => $method,
            CURLOPT_HTTPHEADER => $headers,
            CURLOPT_CONNECTTIMEOUT => 3,
            CURLOPT_TIMEOUT => 50,
            CURLOPT_FOLLOWLOCATION => false,
            CURLOPT_PROXY => '',
            CURLOPT_PROTOCOLS => CURLPROTO_HTTP,
        ]);
        if ($body !== null) {
            curl_setopt($curl, CURLOPT_POSTFIELDS, json_encode($body, JSON_THROW_ON_ERROR));
        }
        $raw = curl_exec($curl);
        $status = (int) curl_getinfo($curl, CURLINFO_RESPONSE_CODE);
        curl_close($curl);
        if ($raw === false || $status === 0) {
            // A trade timeout has an uncertain outcome. The caller must retain its original key.
            throw new RuntimeException('Connector response unavailable. Retain the original trade request key.');
        }
        $data = json_decode($raw, true, 512, JSON_THROW_ON_ERROR | JSON_BIGINT_AS_STRING);
        return ['status' => $status, 'body' => $data];
    }
}
