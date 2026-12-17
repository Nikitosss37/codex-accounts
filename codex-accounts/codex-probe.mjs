#!/usr/bin/env node
// Небольшой HTTP-пробник на том же Node/undici, что и роутер Codex.
// Читает JSON из stdin: {url, method?, headers?, proxy?, timeout_ms?, max_bytes?}
// Печатает в stdout одну JSON-строку: {ok, status, error?}. Тела ответов не логируются.
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';

const require = createRequire(import.meta.url);

function loadUndici() {
  const candidates = [
    process.env.CODEX_UNDICI_PATH,
    path.join(os.homedir(), '.local/node/lib/node_modules/codex-multi-auth/node_modules/undici'),
  ].filter(Boolean);
  let lastErr;
  for (const candidate of candidates) {
    try {
      return require(candidate);
    } catch (err) {
      lastErr = err;
    }
  }
  try {
    return require('undici');
  } catch (err) {
    lastErr = err;
  }
  throw lastErr || new Error('undici_not_found');
}

function sanitize(text) {
  return String(text || '')
    .replace(/([a-z][a-z0-9+.-]*:\/\/)[^/\s@]+@/gi, '$1***@')
    .slice(0, 240);
}

function readStdin() {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    process.stdin.on('data', (chunk) => {
      total += chunk.length;
      if (total > 1024 * 1024) {
        reject(new Error('stdin_too_large'));
        return;
      }
      chunks.push(chunk);
    });
    process.stdin.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
    process.stdin.on('error', reject);
  });
}

function errorCode(err) {
  if (!err) return 'error';
  const cause = err.cause || {};
  const code = cause.code || err.code || cause.name || err.name;
  return sanitize(code || 'error');
}

(async () => {
  let result = { ok: false, status: 0, error: 'unknown' };
  let dispatcher = null;
  try {
    const input = JSON.parse(await readStdin());
    const url = String(input.url || '').trim();
    if (!/^https?:\/\//i.test(url)) throw new Error('invalid_url');
    const method = String(input.method || 'GET').toUpperCase();
    const timeoutMs = Math.max(1000, Math.min(60000, Number(input.timeout_ms) || 12000));
    const maxBytes = Math.max(1024, Math.min(4 * 1024 * 1024, Number(input.max_bytes) || 65536));
    const undici = loadUndici();
    const fetchImpl = undici.fetch || globalThis.fetch;
    const headers = {};
    for (const [key, value] of Object.entries(input.headers || {})) {
      if (typeof value === 'string') headers[key] = value;
    }
    const proxy = typeof input.proxy === 'string' ? input.proxy.trim() : '';
    if (proxy) dispatcher = new undici.ProxyAgent(proxy);
    else dispatcher = new undici.Agent();
    const res = await fetchImpl(url, {
      method,
      headers,
      dispatcher,
      redirect: 'manual',
      signal: AbortSignal.timeout(timeoutMs),
    });
    let body = '';
    if (res.body && typeof res.body.getReader === 'function') {
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let read = 0;
      while (read < maxBytes) {
        const { value, done } = await reader.read();
        if (done) break;
        read += value.byteLength;
        body += decoder.decode(value, { stream: true });
      }
      try { await reader.cancel(); } catch {}
    }
    result = { ok: res.status >= 200 && res.status < 300, status: res.status };
  } catch (err) {
    result = { ok: false, status: 0, error: errorCode(err) };
  } finally {
    try {
      if (dispatcher && typeof dispatcher.close === 'function') await dispatcher.close();
    } catch {}
  }
  process.stdout.write(JSON.stringify(result) + '\n');
})().catch((err) => {
  process.stdout.write(JSON.stringify({ ok: false, status: 0, error: errorCode(err) }) + '\n');
  process.exitCode = 1;
});
