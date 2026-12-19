#!/usr/bin/env node
// Local gateway for Codex desktop -> VM single-account routers + local fallback.
import http from 'node:http';
import net from 'node:net';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);

const MAX_BODY = 256 * 1024 * 1024;
const HEADER_TIMEOUT_MS = Number(process.env.CODEX_GATEWAY_HEADER_TIMEOUT_MS) || 30000;
const PENDING_TIMEOUT_MS = Number(process.env.CODEX_GATEWAY_PENDING_TIMEOUT_MS) || 60000;
const WS_PING_INTERVAL_MS = 15000;
const RETRY_STATUSES = new Set([401, 429, 500, 502, 503, 504]);
const TERMINAL_EVENTS = new Set([
  'response.completed',
  'response.failed',
  'response.incomplete',
  'response.cancelled',
  'response.done',
  'error',
]);
const WS_STRIP_HEADERS = new Set([
  'host',
  'origin',
  'connection',
  'upgrade',
  'sec-websocket-key',
  'sec-websocket-version',
  'sec-websocket-extensions',
  'sec-websocket-protocol',
  'authorization',
  'x-api-key',
  'proxy-connection',
]);

function log(msg) {
  console.log(`[gateway] ${msg}`);
}

function die(msg) {
  console.error(`[gateway] ${msg}`);
  process.exit(1);
}

function expandHome(p) {
  if (typeof p !== 'string') return p;
  if (p === '~') return os.homedir();
  if (p.startsWith('~/') || p.startsWith('~\\')) return path.join(os.homedir(), p.slice(2));
  return p;
}

function loadWs() {
  const specs = [
    'ws',
    path.join(os.homedir(), '.local/node/lib/node_modules/codex-multi-auth/node_modules/ws'),
  ];
  let lastErr = null;
  for (const spec of specs) {
    try {
      return require(spec);
    } catch (err) {
      lastErr = err;
    }
  }
  die(`cannot load ws module: ${lastErr ? lastErr.message : 'not found'}`);
}

function validPort(v) {
  return Number.isInteger(v) && v >= 1 && v <= 65535;
}

function loadConfig() {
  const configPath =
    process.env.CODEX_GATEWAY_CONFIG ||
    path.join(os.homedir(), '.config/codex-multi-auth/router-gateway.json');
  let raw;
  try {
    raw = fs.readFileSync(configPath, 'utf8');
  } catch (err) {
    die(`cannot read config ${configPath}: ${err.code || err.message}`);
  }
  let cfg;
  try {
    cfg = JSON.parse(raw);
  } catch (err) {
    die(`invalid config JSON in ${configPath}: ${err.message}`);
  }
  if (!cfg || typeof cfg !== 'object' || Array.isArray(cfg)) die('config must be a JSON object');

  const listenPort = Number(cfg.listen_port);
  if (!validPort(listenPort)) die('missing or invalid listen_port');
  const listenHost =
    typeof cfg.listen_host === 'string' && cfg.listen_host.trim() ? cfg.listen_host.trim() : '127.0.0.1';

  if (!Array.isArray(cfg.backends) || cfg.backends.length === 0) {
    die('missing or empty backends list');
  }
  const backends = cfg.backends.map((b, i) => {
    if (!b || typeof b !== 'object') die(`invalid backend at index ${i}`);
    const host = typeof b.host === 'string' ? b.host.trim() : '';
    const port = Number(b.port);
    if (!host) die(`backend at index ${i} is missing host`);
    if (!validPort(port)) die(`backend at index ${i} has invalid port`);
    return {
      name: typeof b.name === 'string' && b.name ? b.name : `backend${i}`,
      email: typeof b.email === 'string' ? b.email : '',
      host,
      port,
      warmupUntil:
        typeof b.warmup_until === 'number' && Number.isFinite(b.warmup_until)
          ? b.warmup_until
          : null,
      warmupStartedAt:
        typeof b.warmup_started_at === 'number' && Number.isFinite(b.warmup_started_at)
          ? b.warmup_started_at
          : null,
      warmupPercents: Array.isArray(b.warmup_percents)
        ? b.warmup_percents
            .map(Number)
            .filter((n) => Number.isFinite(n) && n > 0 && n <= 100)
        : null,
      warmupBudgets: Array.isArray(b.warmup_budgets)
        ? b.warmup_budgets
            .map(Number)
            .filter((n) => Number.isFinite(n) && n >= 0)
        : null,
      up: false,
      _kind: 'backend',
    };
  });

  let fallback = null;
  if (cfg.fallback !== undefined && cfg.fallback !== null) {
    const f = cfg.fallback;
    if (typeof f !== 'object' || Array.isArray(f)) die('invalid fallback');
    const host = typeof f.host === 'string' ? f.host.trim() : '';
    const port = Number(f.port);
    if (!host) die('fallback is missing host');
    if (!validPort(port)) die('fallback has invalid port');
    fallback = {
      name: typeof f.name === 'string' && f.name ? f.name : 'fallback',
      host,
      port,
      up: false,
      _kind: 'fallback',
    };
  }

  const statePath = expandHome(
    typeof cfg.state_path === 'string' && cfg.state_path
      ? cfg.state_path
      : '~/.local/state/codex-multi-auth/app-bind/runtime-rotation-app-bind.json',
  );

  const numOr = (v, d) => (Number.isFinite(Number(v)) && Number(v) > 0 ? Number(v) : d);

  // Секция прогрева: длительность кулдауна и пути к квотам/пулу аккаунтов.
  const warmupRaw = cfg.warmup && typeof cfg.warmup === 'object' ? cfg.warmup : {};
  const cooldownNum = Number(warmupRaw.cooldown_minutes);
  const warmupSettings = {
    cooldownMs:
      (Number.isFinite(cooldownNum) && cooldownNum >= 0 ? cooldownNum : 30) * 60_000,
    quotaCachePath: expandHome(
      typeof warmupRaw.quota_cache === 'string' && warmupRaw.quota_cache
        ? warmupRaw.quota_cache
        : '~/.codex/multi-auth/quota-cache.json',
    ),
    accountsStorePath: expandHome(
      typeof warmupRaw.accounts_store === 'string' && warmupRaw.accounts_store
        ? warmupRaw.accounts_store
        : '~/.codex/multi-auth/openai-codex-accounts.json',
    ),
  };

  return {
    configPath,
    listenHost,
    listenPort,
    statePath,
    backends,
    fallback,
    warmupSettings,
    probeIntervalMs: numOr(cfg.probe_interval_ms, 2000),
    probeTimeoutMs: numOr(cfg.probe_timeout_ms, 700),
    connectTimeoutMs: numOr(cfg.connect_timeout_ms, 1500),
    pauseMs: numOr(cfg.pause_ms, 200),
    failureStatuses: Array.isArray(cfg.failure_statuses)
      ? new Set(cfg.failure_statuses.map(Number))
      : RETRY_STATUSES,
  };
}

const cfg = loadConfig();
const wsModule = loadWs();
const WebSocket = wsModule.WebSocket || wsModule;
const WebSocketServer = wsModule.WebSocketServer;
if (typeof WebSocket !== 'function' || typeof WebSocketServer !== 'function') {
  die('loaded ws module does not provide WebSocket/WebSocketServer');
}

const { listenHost, listenPort, statePath, backends, fallback, warmupSettings, probeIntervalMs, probeTimeoutMs, connectTimeoutMs, pauseMs, failureStatuses } = cfg;

// ---------------------------------------------------------------------------
// API key reader (best-effort, cached; re-reads when empty)
// ---------------------------------------------------------------------------
let cachedApiKey = '';

function refreshApiKey(force = false) {
  if (cachedApiKey && !force) return cachedApiKey;
  try {
    const raw = fs.readFileSync(statePath, 'utf8');
    const j = JSON.parse(raw);
    if (j && typeof j.clientApiKey === 'string' && j.clientApiKey.trim()) {
      cachedApiKey = j.clientApiKey.trim();
    }
  } catch {
    // best-effort; file may not exist yet
  }
  return cachedApiKey;
}

async function ensureApiKey() {
  refreshApiKey();
  if (cachedApiKey) return cachedApiKey;
  for (let i = 0; i < 10 && !cachedApiKey; i++) {
    await new Promise((r) => setTimeout(r, 100));
    refreshApiKey();
  }
  return cachedApiKey;
}

// ---------------------------------------------------------------------------
// Backend state / probing
// ---------------------------------------------------------------------------
let stopping = false;
let probeTimer = null;
let quotaTimer = null;

function backendLabel(b) {
  return `${b._kind} ${b.name} ${b.port}`;
}

function setBackendUp(b, ok, forceLog = false) {
  const was = b.up === true;
  const now = !!ok;
  b.up = now;
  if (was !== now || forceLog) {
    log(`[${backendLabel(b)}] ${now ? 'up' : 'down'}`);
  }
}

function tcpProbe(host, port, timeoutMs) {
  return new Promise((resolve) => {
    let done = false;
    let timer = null;
    const sock = net.connect({ host, port });
    const finish = (ok) => {
      if (done) return;
      done = true;
      if (timer) clearTimeout(timer);
      sock.removeAllListeners();
      sock.on('error', () => {});
      try {
        sock.destroy();
      } catch {}
      resolve(ok);
    };
    timer = setTimeout(() => finish(false), timeoutMs);
    sock.once('connect', () => finish(true));
    sock.once('error', () => finish(false));
  });
}

async function probeRound() {
  if (stopping) return;
  refreshApiKey(true);
  const targets = [...backends];
  if (fallback) targets.push(fallback);
  await Promise.all(
    targets.map(async (b) => {
      let ok = false;
      try {
        ok = await tcpProbe(b.host, b.port, probeTimeoutMs);
      } catch {
        ok = false;
      }
      setBackendUp(b, ok);
    }),
  );
  if (stopping) return;
  probeTimer = setTimeout(() => {
    probeRound().catch((err) => log(`probe error: ${err.message}`));
  }, probeIntervalMs);
  if (probeTimer.unref) probeTimer.unref();
}

const FULL_WEIGHT = 1;
// Legacy: ровный вес 0.25, если у бэкенда задан только warmup_until
// (без warmup_started_at и кривой) — старые записи конфига.
const WARMUP_WEIGHT = 0.25;
const DAY_MS = 24 * 60 * 60 * 1000;
const smoothWeights = new Map();
// Дневные бюджеты запросов: backend -> {date, count}; счёт сбрасывается при смене дня.
const dailyUse = new Map();
// Кулдаун выжженных аккаунтов: backend -> timestamp ms.
const cooldownUntil = new Map();
// Один лог на исчерпание дневного бюджета (backend -> дата).
const budgetLogged = new Map();

function todayKey(now) {
  const d = new Date(now);
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  return `${d.getFullYear()}-${mm}-${dd}`;
}

// Состояние прогрева бэкенда: доля трафика (в процентах) и дневной бюджет.
// Новые аккаунты (warmup_started_at + кривая) идут по дням: 15% / 35% / 70% / 100%.
// Старые (только warmup_until) сохраняют legacy-поведение. null — прогрев закончен.
function warmupInfo(b, now) {
  if (typeof b.warmupUntil !== 'number' || now >= b.warmupUntil) return null;
  if (
    typeof b.warmupStartedAt === 'number' &&
    Array.isArray(b.warmupPercents) &&
    b.warmupPercents.length > 0
  ) {
    const dayIndex = Math.max(0, Math.floor((now - b.warmupStartedAt) / DAY_MS));
    const idx = Math.min(dayIndex, b.warmupPercents.length - 1);
    let budget = null;
    if (
      Array.isArray(b.warmupBudgets) &&
      b.warmupBudgets.length > 0 &&
      dayIndex < b.warmupBudgets.length
    ) {
      budget = b.warmupBudgets[dayIndex];
    }
    return { percent: b.warmupPercents[idx], budget, dayIndex };
  }
  return { percent: WARMUP_WEIGHT * 100, budget: null, dayIndex: 0 };
}

function backendWeight(b, now) {
  const info = warmupInfo(b, now);
  return info ? info.percent / 100 : FULL_WEIGHT;
}

// Учёт отправленного запроса (для дневных бюджетов прогрева).
function noteRequest(b, now) {
  if (!b || b._kind !== 'backend') return;
  const key = todayKey(now);
  const rec = dailyUse.get(b);
  if (!rec || rec.date !== key) dailyUse.set(b, { date: key, count: 1 });
  else rec.count += 1;
}

// Сколько запросов осталось в сегодняшнем бюджете (Infinity — без лимита).
function warmupBudgetLeft(b, now) {
  const info = warmupInfo(b, now);
  if (!info || info.budget == null) return Infinity;
  const rec = dailyUse.get(b);
  if (!rec || rec.date !== todayKey(now)) return info.budget;
  return Math.max(0, info.budget - rec.count);
}

function setCooldown(b, untilMs, reason) {
  const now = Date.now();
  const target = Math.max(untilMs, now);
  const cur = cooldownUntil.get(b) || 0;
  if (target <= cur) return;
  cooldownUntil.set(b, target);
  log(
    `[warmup] ${backendLabel(b)}: кулдаун до ${new Date(target).toLocaleString('ru-RU')} (${reason})`,
  );
}

function inCooldown(b, now) {
  const until = cooldownUntil.get(b);
  if (typeof until !== 'number') return false;
  if (until <= now) {
    cooldownUntil.delete(b);
    return false;
  }
  return true;
}

// Автокулдаун при выжигании: сверяет пул аккаунтов (email -> accountId) с
// кэшем квот и ставит кулдаун аккаунтам с 429 или окном в 100% — до сброса окна.
function refreshQuotaCooldowns() {
  if (stopping) return;
  let quota = null;
  let store = null;
  try {
    quota = JSON.parse(fs.readFileSync(warmupSettings.quotaCachePath, 'utf8'));
  } catch {
    return;
  }
  try {
    store = JSON.parse(fs.readFileSync(warmupSettings.accountsStorePath, 'utf8'));
  } catch {
    store = null;
  }
  if (!quota || typeof quota !== 'object') return;
  const byAccountId =
    quota.byAccountId && typeof quota.byAccountId === 'object' ? quota.byAccountId : {};
  const emailToId = new Map();
  if (store && Array.isArray(store.accounts)) {
    for (const acc of store.accounts) {
      if (
        acc &&
        typeof acc === 'object' &&
        typeof acc.email === 'string' &&
        acc.accountId != null
      ) {
        emailToId.set(acc.email.trim().toLowerCase(), String(acc.accountId));
      }
    }
  }
  const now = Date.now();
  for (const b of backends) {
    const email = typeof b.email === 'string' ? b.email.trim().toLowerCase() : '';
    const accountId = email ? emailToId.get(email) : null;
    const entry = accountId ? byAccountId[accountId] : null;
    if (!entry || typeof entry !== 'object') continue;
    const windows = [];
    for (const w of [entry.primary, entry.secondary]) {
      if (w && typeof w === 'object' && Number(w.usedPercent) >= 100) windows.push(w);
    }
    const rateLimited = entry.status === 429;
    if (!rateLimited && windows.length === 0) continue;
    let until = now + warmupSettings.cooldownMs;
    for (const w of windows) {
      if (
        typeof w.resetAtMs === 'number' &&
        Number.isFinite(w.resetAtMs) &&
        w.resetAtMs > until
      ) {
        until = w.resetAtMs;
      }
    }
    setCooldown(b, until, windows.length > 0 ? 'лимит 100%' : '429 в кэше квот');
  }
}

// Ordered candidate list: weighted first VM backend (up only, not in
// cooldown, daily warmup budget not exhausted), remaining up VM backends in
// round-robin order after it (same filters), then fallback.
function nextCandidates() {
  const now = Date.now();
  const upEntries = [];
  for (const b of backends) {
    if (!b.up) {
      if (smoothWeights.has(b)) smoothWeights.delete(b);
      continue;
    }
    if (inCooldown(b, now)) continue;
    if (warmupBudgetLeft(b, now) <= 0) {
      const key = todayKey(now);
      if (budgetLogged.get(b) !== key) {
        budgetLogged.set(b, key);
        log(`[warmup] ${backendLabel(b)}: дневной бюджет исчерпан, отдыхает до завтра`);
      }
      continue;
    }
    upEntries.push({ b, weight: backendWeight(b, now), current: 0 });
  }
  let totalWeight = 0;
  let best = null;
  for (const entry of upEntries) {
    entry.current = (smoothWeights.get(entry.b) || 0) + entry.weight;
    totalWeight += entry.weight;
    if (!best || entry.current > best.current) best = entry;
  }
  const list = [];
  if (best) {
    for (const entry of upEntries) {
      smoothWeights.set(
        entry.b,
        entry === best ? entry.current - totalWeight : entry.current,
      );
    }
    const chosen = best.b;
    list.push(chosen);
    const available = new Set(upEntries.map((e) => e.b));
    const chosenIndex = backends.indexOf(chosen);
    for (let i = 1; i < backends.length; i++) {
      const b = backends[(chosenIndex + i) % backends.length];
      if (b.up && b !== chosen && available.has(b)) list.push(b);
    }
  }
  if (fallback && !inCooldown(fallback, now)) list.push(fallback);
  return list;
}

function requestAllowed(req) {
  if (req.headers.origin) return false;
  const rawHost = String(req.headers.host || '').trim().toLowerCase();
  if (!rawHost) return false;
  let host;
  try {
    host = new URL(`http://${rawHost}`).hostname.toLowerCase();
  } catch {
    return false;
  }
  const allowed = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);
  if (listenHost) allowed.add(String(listenHost).toLowerCase());
  return allowed.has(host);
}

// ---------------------------------------------------------------------------
// HTTP handling
// ---------------------------------------------------------------------------
function readRequestBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    let done = false;
    const cleanup = () => {
      req.removeListener('data', onData);
      req.removeListener('end', onEnd);
      req.removeListener('error', onError);
      req.removeListener('aborted', onAborted);
    };
    const finish = (err, value) => {
      if (done) return;
      done = true;
      cleanup();
      if (err) reject(err);
      else resolve(value);
    };
    function onData(chunk) {
      total += chunk.length;
      if (total > MAX_BODY) {
        const err = new Error('body_too_large');
        err.code = 'BODY_TOO_LARGE';
        finish(err);
        return;
      }
      chunks.push(chunk);
    }
    function onEnd() {
      finish(null, Buffer.concat(chunks, total));
    }
    function onError(err) {
      finish(err);
    }
    function onAborted() {
      finish(new Error('client_aborted'));
    }
    req.on('data', onData);
    req.on('end', onEnd);
    req.on('error', onError);
    req.on('aborted', onAborted);
  });
}

function sendJson(res, status, obj) {
  if (res.writableEnded || res.destroyed) return;
  const body = Buffer.from(JSON.stringify(obj));
  try {
    res.writeHead(status, {
      'Content-Type': 'application/json',
      'Content-Length': body.length,
      Connection: 'close',
    });
    res.end(body);
  } catch {
    try {
      res.socket?.destroy();
    } catch {}
  }
}

function buildOutboundHeaders(clientHeaders, key, body) {
  const out = {};
  for (const [k, v] of Object.entries(clientHeaders || {})) {
    if (v === undefined) continue;
    const lk = k.toLowerCase();
    if (
      lk === 'proxy-connection' ||
      lk === 'connection' ||
      lk === 'keep-alive' ||
      lk === 'proxy-authorization' ||
      lk === 'transfer-encoding' ||
      lk === 'te' ||
      lk === 'trailer' ||
      lk === 'upgrade' ||
      lk === 'expect' ||
      lk === 'host' ||
      lk === 'content-length' ||
      lk === 'authorization' ||
      lk === 'x-api-key'
    ) {
      continue;
    }
    out[k] = v;
  }
  out.authorization = `Bearer ${key}`;
  const hadApiKey = Object.keys(clientHeaders || {}).some((k) => k.toLowerCase() === 'x-api-key');
  if (hadApiKey) out['x-api-key'] = key;
  out.connection = 'close';
  out['content-length'] = String(body.length);
  return out;
}

function streamRawResponse(upReq, upRes, socket, req) {
  if (socket.destroyed) {
    try {
      upRes.destroy();
      upReq.destroy();
    } catch {}
    return;
  }
  const statusCode = upRes.statusCode || 502;
  const statusMessage = upRes.statusMessage || http.STATUS_CODES[statusCode] || '';
  const raw = upRes.rawHeaders || [];
  const noBody =
    req.method === 'HEAD' ||
    statusCode === 204 ||
    statusCode === 304 ||
    (statusCode >= 100 && statusCode < 200);
  let hasLength = false;
  for (let i = 0; i + 1 < raw.length; i += 2) {
    if (String(raw[i]).toLowerCase() === 'content-length') hasLength = true;
  }
  const useChunked = !noBody && !hasLength;
  const skip = new Set(['connection', 'keep-alive', 'proxy-connection', 'transfer-encoding', 'upgrade']);
  let head = `HTTP/1.1 ${statusCode} ${statusMessage}\r\n`;
  for (let i = 0; i + 1 < raw.length; i += 2) {
    const name = raw[i];
    const value = raw[i + 1];
    if (skip.has(String(name).toLowerCase())) continue;
    head += `${name}: ${value}\r\n`;
  }
  if (useChunked) head += 'Transfer-Encoding: chunked\r\n';
  head += 'Connection: close\r\n\r\n';
  let finished = false;
  let failed = false;
  const fail = () => {
    if (finished || failed) return;
    failed = true;
    try {
      upRes.destroy();
      upReq.destroy();
    } catch {}
    try {
      if (!socket.destroyed) socket.destroy();
    } catch {}
  };
  upRes.on('error', fail);
  upRes.on('aborted', fail);
  upRes.on('close', () => {
    if (!finished && !failed) fail();
  });
  socket.on('close', () => {
    try {
      upRes.destroy();
      upReq.destroy();
    } catch {}
  });
  try {
    socket.write(head);
  } catch {
    fail();
    return;
  }
  if (noBody) {
    finished = true;
    upRes.resume();
    try {
      socket.end();
    } catch {}
    return;
  }
  upRes.on('data', (chunk) => {
    if (finished || failed || socket.destroyed || !socket.writable) {
      fail();
      return;
    }
    let data = chunk;
    if (useChunked) {
      if (!chunk.length) return;
      data = Buffer.concat([Buffer.from(chunk.length.toString(16) + '\r\n'), chunk, Buffer.from('\r\n')]);
    }
    let ok = false;
    try {
      ok = socket.write(data);
    } catch {
      ok = false;
    }
    if (!ok && !socket.destroyed) {
      upRes.pause();
      socket.once('drain', () => {
        if (!socket.destroyed && !finished && !failed) upRes.resume();
        else fail();
      });
    }
  });
  upRes.on('end', () => {
    if (finished || failed || socket.destroyed) return;
    finished = true;
    try {
      if (useChunked) socket.write('0\r\n\r\n');
      socket.end();
    } catch {}
  });
}

function attemptHttp(backend, req, body, clientSocket, setCurrent, key, isClientClosed) {
  return new Promise((resolve) => {
    let done = false;
    let phase = 'connecting'; // connecting | streaming | done
    let connectTimer = null;
    let headerTimer = null;
    const resolveOnce = (outcome) => {
      if (done) return;
      done = true;
      if (connectTimer) {
        clearTimeout(connectTimer);
        connectTimer = null;
      }
      if (headerTimer) {
        clearTimeout(headerTimer);
        headerTimer = null;
      }
      resolve(outcome);
    };
    const headers = buildOutboundHeaders(req.headers, key, body);
    headers.host = `${formatHost(backend.host)}${Number(backend.port) === 80 ? '' : `:${backend.port}`}`;
    let upReq;
    try {
      upReq = http.request({
        host: backend.host,
        port: backend.port,
        method: req.method,
        path: req.url,
        headers,
        agent: false,
      });
    } catch (err) {
      log(`[${backendLabel(backend)}] request setup error: ${err.code || err.message}`);
      resolveOnce('failed');
      return;
    }
    const clearTimers = () => {
      if (connectTimer) {
        clearTimeout(connectTimer);
        connectTimer = null;
      }
      if (headerTimer) {
        clearTimeout(headerTimer);
        headerTimer = null;
      }
    };
    setCurrent(upReq);
    upReq.on('socket', (sock) => {
      sock.on('error', () => {});
      sock.once('connect', () => {
        if (!isClientClosed()) setBackendUp(backend, true);
        if (phase === 'connecting' && !headerTimer) {
          headerTimer = setTimeout(() => {
            if (phase === 'connecting') {
              try {
                upReq.destroy(new Error('response_header_timeout'));
              } catch {}
            }
          }, HEADER_TIMEOUT_MS);
          if (headerTimer.unref) headerTimer.unref();
        }
      });
      if (sock.connecting) {
        connectTimer = setTimeout(() => {
          if (sock.connecting && phase === 'connecting') {
            try {
              upReq.destroy(new Error('connect_timeout'));
            } catch {}
          }
        }, connectTimeoutMs);
        if (connectTimer.unref) connectTimer.unref();
        const clearConnectTimer = () => {
          if (connectTimer) {
            clearTimeout(connectTimer);
            connectTimer = null;
          }
        };
        sock.once('connect', clearConnectTimer);
        sock.once('close', clearTimers);
        sock.once('error', clearTimers);
      }
    });
    upReq.on('error', (err) => {
      if (phase === 'connecting') {
        if (!isClientClosed()) {
          setBackendUp(backend, false);
          log(`[${backendLabel(backend)}] request error: ${err.code || err.message}`);
        }
        phase = 'done';
        setCurrent(null);
        resolveOnce(isClientClosed() ? 'client_closed' : 'failed');
      } else if (phase === 'streaming') {
        if (!clientSocket.destroyed) clientSocket.destroy();
      }
    });
    upReq.on('response', (upRes) => {
      if (phase !== 'connecting') {
        try {
          upRes.resume();
        } catch {}
        return;
      }
      if (headerTimer) {
        clearTimeout(headerTimer);
        headerTimer = null;
      }
      const status = upRes.statusCode || 0;
      if (failureStatuses.has(status)) {
        phase = 'done';
        setCurrent(null);
        if (status === 429) {
          setCooldown(backend, Date.now() + warmupSettings.cooldownMs, '429 от бэкенда');
        }
        log(`[${backendLabel(backend)}] status ${status}, trying next`);
        try {
          upRes.destroy();
          upReq.destroy();
        } catch {}
        resolveOnce(isClientClosed() ? 'client_closed' : 'failed');
        return;
      }
      phase = 'streaming';
      setCurrent(upReq);
      streamRawResponse(upReq, upRes, clientSocket, req);
      resolveOnce('streaming');
    });
    upReq.end(body);
  });
}

async function handleHttp(req, res) {
  const clientSocket = req.socket;
  clientSocket.on('error', () => {});
  res.on('error', () => {});
  const key = await ensureApiKey();
  if (!key) {
    sendJson(res, 503, { error: 'api_key_unavailable' });
    return;
  }
  let body;
  try {
    body = await readRequestBody(req);
  } catch (err) {
    if (err && err.code === 'BODY_TOO_LARGE') sendJson(res, 413, { error: 'body_too_large' });
    else if (!clientSocket.destroyed) {
      try {
        clientSocket.destroy();
      } catch {}
    }
    return;
  }
  if (clientSocket.destroyed) return;

  const candidates = nextCandidates();
  if (candidates.length === 0) {
    sendJson(res, 502, { error: 'no_backends_available' });
    return;
  }

  let clientClosed = false;
  let currentUpReq = null;
  const setCurrent = (r) => {
    currentUpReq = r;
  };
  const onClientClose = () => {
    clientClosed = true;
    if (currentUpReq) {
      try {
        currentUpReq.destroy();
      } catch {}
    }
  };
  clientSocket.once('close', onClientClose);

  for (let i = 0; i < candidates.length; i++) {
    if (clientClosed || clientSocket.destroyed) return;
    const backend = candidates[i];
    noteRequest(backend, Date.now());
    const outcome = await attemptHttp(
      backend,
      req,
      body,
      clientSocket,
      setCurrent,
      key,
      () => clientClosed,
    );
    if (outcome === 'streaming') return;
    if (outcome === 'client_closed') return;
  }
  if (!clientClosed && !clientSocket.destroyed) {
    sendJson(res, 502, { error: 'all_backends_failed' });
  }
}

// ---------------------------------------------------------------------------
// WebSocket gateway
// ---------------------------------------------------------------------------
function buildUpstreamHeaders(clientHeaders, key) {
  const out = {};
  for (const [k, v] of Object.entries(clientHeaders || {})) {
    if (v === undefined) continue;
    if (WS_STRIP_HEADERS.has(k.toLowerCase())) continue;
    out[k] = v;
  }
  out.Authorization = `Bearer ${key}`;
  const hadApiKey = Object.keys(clientHeaders || {}).some((k) => k.toLowerCase() === 'x-api-key');
  if (hadApiKey) out['x-api-key'] = key;
  return out;
}

function formatHost(host) {
  return host.includes(':') && !host.startsWith('[') ? `[${host}]` : host;
}

function buildUpstreamUrl(backend, reqPath) {
  let p = reqPath || '/';
  if (!p.startsWith('/')) p = '/' + p;
  return `ws://${formatHost(backend.host)}:${backend.port}${p}`;
}

function sendClient(session, text) {
  if (session.closed) return;
  const ws = session.ws;
  if (ws.readyState !== WebSocket.OPEN) return;
  if (ws.bufferedAmount > 64 * 1024 * 1024) {
    try {
      ws.terminate();
    } catch {}
    return;
  }
  try {
    ws.send(text);
  } catch {}
}

function connectUpstream(session, backend, rec) {
  return (async () => {
    const key = await ensureApiKey();
    if (session.closed) throw new Error('session_closed');
    if (!key) throw new Error('api_key_unavailable');
    const headers = buildUpstreamHeaders(session.headers, key);
    const url = buildUpstreamUrl(backend, session.path);
    return await new Promise((resolve, reject) => {
      let settled = false;
      let upWs;
      try {
        upWs = new WebSocket(url, {
          perMessageDeflate: false,
          maxPayload: MAX_BODY,
          handshakeTimeout: 3000,
          headers,
        });
      } catch (err) {
        rec.state = 'failed';
        if (session.upstreams.get(backend) === rec) session.upstreams.delete(backend);
        reject(err);
        return;
      }
      rec.ws = upWs;
      upWs.on('open', () => {
        if (settled) return;
        if (session.closed) {
          settled = true;
          rec.state = 'failed';
          if (session.upstreams.get(backend) === rec) session.upstreams.delete(backend);
          try {
            upWs.terminate();
          } catch {}
          reject(new Error('session_closed'));
          return;
        }
        settled = true;
        rec.state = 'open';
        rec.opened = true;
        rec.isAlive = true;
        setBackendUp(backend, true);
        const pingTimer = setInterval(() => {
          if (session.closed || !rec.ws || rec.ws.readyState !== WebSocket.OPEN) return;
          if (rec.isAlive === false) {
            try {
              rec.ws.terminate();
            } catch {}
            return;
          }
          rec.isAlive = false;
          try {
            rec.ws.ping();
          } catch {}
        }, WS_PING_INTERVAL_MS);
        if (pingTimer.unref) pingTimer.unref();
        rec.pingTimer = pingTimer;
        upWs.on('pong', () => {
          rec.isAlive = true;
        });
        upWs.on('message', (data, isBinary) => {
          if (session.closed) return;
          rec.isAlive = true;
          const text =
            typeof data === 'string'
              ? data
              : Buffer.isBuffer(data)
                ? data.toString('utf8')
                : Buffer.from(data).toString('utf8');
          handleUpstreamMessage(session, rec, text);
        });
        resolve(rec);
      });
      upWs.on('error', () => {
        if (!settled) {
          settled = true;
          rec.state = 'failed';
          if (session.upstreams.get(backend) === rec) session.upstreams.delete(backend);
          if (!session.closed) setBackendUp(backend, false);
          reject(new Error('upstream_connect_error'));
        }
        // post-open errors are followed by close; close handler cleans up
      });
      upWs.on('close', () => {
        if (rec.pingTimer) {
          clearInterval(rec.pingTimer);
          rec.pingTimer = null;
        }
        if (!settled) {
          settled = true;
          rec.state = 'failed';
          if (session.upstreams.get(backend) === rec) session.upstreams.delete(backend);
          reject(new Error('upstream_closed_before_open'));
          return;
        }
        if (rec.opened && !rec.closeHandled) handleUpstreamClosed(session, rec);
      });
    });
  })();
}

function getOrConnectUpstream(session, backend) {
  const existing = session.upstreams.get(backend);
  if (existing) {
    if (existing.state === 'open') return Promise.resolve(existing);
    if (existing.state === 'connecting' && existing.connectPromise) return existing.connectPromise;
  }
  const rec = {
    backend,
    ws: null,
    state: 'connecting',
    connectPromise: null,
    opened: false,
    closeHandled: false,
    session,
  };
  session.upstreams.set(backend, rec);
  const p = connectUpstream(session, backend, rec);
  rec.connectPromise = p;
  return p;
}

function clearPendingTimer(pending) {
  if (pending && pending.timer) {
    clearTimeout(pending.timer);
    pending.timer = null;
  }
}

function startNextPending(session) {
  if (session.closed || session.pending) return;
  while (session.pendingQueue.length > 0) {
    const raw = session.pendingQueue.shift();
    if (startPending(session, raw)) return;
  }
}

function finishPendingFailure(session, pending) {
  if (session.pending !== pending) return;
  clearPendingTimer(pending);
  const out =
    pending.lastErrorRaw ||
    JSON.stringify({
      type: 'error',
      error: { message: 'upstream_unavailable', code: 'upstream_unavailable' },
    });
  session.pending = null;
  sendClient(session, out);
  startNextPending(session);
}

function tryNextCandidate(session, pending) {
  if (session.closed || session.pending !== pending) return;
  clearPendingTimer(pending);
  const next = pending.candidates.find((b) => !pending.tried.has(b));
  if (!next) {
    finishPendingFailure(session, pending);
    return;
  }
  pending.tried.add(next);
  pending.backend = next;
  noteRequest(next, Date.now());
  pending.claimed = false;
  sendCreateAttempt(session, pending, next);
}

async function sendCreateAttempt(session, pending, backend) {
  let rec;
  try {
    rec = await getOrConnectUpstream(session, backend);
  } catch {
    if (session.closed || session.pending !== pending) return;
    tryNextCandidate(session, pending);
    return;
  }
  if (session.closed || session.pending !== pending) return;
  if (pending.backend !== backend || rec.state !== 'open') {
    tryNextCandidate(session, pending);
    return;
  }
  try {
    rec.ws.send(pending.raw, { binary: false });
    clearPendingTimer(pending);
    pending.timer = setTimeout(() => {
      if (session.closed || session.pending !== pending) return;
      if (pending.backend === backend && !pending.claimed) {
        log(`[${backendLabel(backend)}] ws response timeout, trying next`);
        pending.tried.add(backend);
        try {
          rec.ws.terminate();
        } catch {}
        tryNextCandidate(session, pending);
      }
    }, PENDING_TIMEOUT_MS);
    if (pending.timer.unref) pending.timer.unref();
  } catch {
    try {
      rec.ws.terminate();
    } catch {}
    if (session.upstreams.get(backend) === rec) session.upstreams.delete(backend);
    if (session.closed || session.pending !== pending) return;
    tryNextCandidate(session, pending);
  }
}

function startPending(session, raw) {
  const candidates = nextCandidates();
  if (candidates.length === 0) {
    sendClient(
      session,
      JSON.stringify({
        type: 'error',
        error: { message: 'no_backends_available', code: 'no_backends_available' },
      }),
    );
    return false;
  }
  const pending = {
    raw,
    candidates,
    tried: new Set(),
    backend: null,
    claimed: false,
    lastErrorRaw: null,
    timer: null,
  };
  session.pending = pending;
  tryNextCandidate(session, pending);
  return true;
}

function handleResponseCreate(session, raw) {
  if (session.pending) {
    if (session.pendingQueue.length < 16) session.pendingQueue.push(raw);
    return;
  }
  startPending(session, raw);
}

function maybeCompletePending(session, pending, msg) {
  if (msg && typeof msg.type === 'string' && TERMINAL_EVENTS.has(msg.type)) {
    if (session.pending === pending) {
      clearPendingTimer(pending);
      session.pending = null;
      startNextPending(session);
    }
  }
}

function handleUpstreamMessage(session, rec, rawText) {
  if (session.closed) return;
  let msg = null;
  try {
    msg = JSON.parse(rawText);
  } catch {
    msg = null;
  }
  const type = msg && typeof msg === 'object' ? msg.type : undefined;
  const pending = session.pending;

  if (pending && rec.backend !== pending.backend) {
    // Запоздавшие кадры/ошибки от уже отброшенной попытки не должны попасть клиенту.
    if (pending.tried.has(rec.backend)) return;
  }

  if (pending && pending.backend === rec.backend) {
    if (!pending.claimed) {
      if (type === 'error') {
        // Error before any response event -> do not forward; retry elsewhere.
        clearPendingTimer(pending);
        pending.lastErrorRaw = rawText;
        pending.tried.add(rec.backend);
        tryNextCandidate(session, pending);
        return;
      }
      pending.claimed = true;
      clearPendingTimer(pending);
      if (msg && msg.response && typeof msg.response.id === 'string') {
        session.ownerByResponseId.set(msg.response.id, rec.backend);
      }
      session.currentOwner = rec.backend;
      sendClient(session, rawText);
      maybeCompletePending(session, pending, msg);
      return;
    }
    // Claimed pending: forward subsequent events from same backend.
    if (msg && msg.response && typeof msg.response.id === 'string') {
      session.ownerByResponseId.set(msg.response.id, rec.backend);
    }
    sendClient(session, rawText);
    maybeCompletePending(session, pending, msg);
    return;
  }

  // Messages unrelated to current pending (e.g. earlier response): forward as-is.
  if (msg && msg.response && typeof msg.response.id === 'string') {
    session.ownerByResponseId.set(msg.response.id, rec.backend);
  }
  sendClient(session, rawText);
}

function handleUpstreamClosed(session, rec) {
  rec.closeHandled = true;
  rec.state = 'closed';
  if (session.upstreams.get(rec.backend) === rec) session.upstreams.delete(rec.backend);
  if (session.closed) return;
  const pending = session.pending;
  if (!pending || pending.backend !== rec.backend) return;
  clearPendingTimer(pending);
  if (!pending.claimed) {
    pending.tried.add(rec.backend);
    tryNextCandidate(session, pending);
  } else {
    session.pending = null;
    sendClient(
      session,
      JSON.stringify({
        type: 'error',
        error: { message: 'upstream_disconnected', code: 'upstream_disconnected' },
      }),
    );
    startNextPending(session);
  }
}

async function forwardToOwner(session, backend, raw) {
  if (session.closed) return;
  try {
    let rec = session.upstreams.get(backend);
    if (!rec || rec.state !== 'open') rec = await getOrConnectUpstream(session, backend);
    if (session.closed) return;
    if (rec.ws && rec.ws.readyState === WebSocket.OPEN) rec.ws.send(raw, { binary: false });
  } catch {
    // concise failure; nothing to forward
  }
}

function handleControl(session, raw, msg) {
  const ids = [];
  if (typeof msg.response_id === 'string') ids.push(msg.response_id);
  if (msg.response && typeof msg.response.id === 'string') ids.push(msg.response.id);
  if (typeof msg.previous_response_id === 'string') ids.push(msg.previous_response_id);
  let owner = null;
  for (const id of ids) {
    if (session.ownerByResponseId.has(id)) {
      owner = session.ownerByResponseId.get(id);
      break;
    }
  }
  if (!owner && session.pending && session.pending.backend) owner = session.pending.backend;
  if (!owner) owner = session.currentOwner;
  if (!owner) return;
  forwardToOwner(session, owner, raw).catch(() => {});
}

function handleClientWs(ws, req) {
  ws.on('error', () => {});
  const session = {
    ws,
    path: req.url || '/',
    headers: { ...(req.headers || {}) },
    upstreams: new Map(),
    pending: null,
    pendingQueue: [],
    ownerByResponseId: new Map(),
    currentOwner: null,
    closed: false,
  };

  ws.on('message', (data, isBinary) => {
    if (session.closed) return;
    if (isBinary) return; // client sends text frames only
    const raw =
      typeof data === 'string'
        ? data
        : Buffer.isBuffer(data)
          ? data.toString('utf8')
          : Buffer.from(data).toString('utf8');
    let msg;
    try {
      msg = JSON.parse(raw);
    } catch {
      return;
    }
    if (!msg || typeof msg !== 'object') return;
    const type = msg.type;
    if (type === 'response.create') {
      handleResponseCreate(session, raw);
    } else if (type === 'response.steer' || type === 'response.interrupt' || type === 'response.cancel') {
      handleControl(session, raw, msg);
    } else {
      const owner = (session.pending && session.pending.backend) || session.currentOwner;
      if (owner) forwardToOwner(session, owner, raw).catch(() => {});
    }
  });

  ws.on('close', () => {
    session.closed = true;
    if (session.pending) clearPendingTimer(session.pending);
    session.pending = null;
    session.pendingQueue = [];
    for (const rec of session.upstreams.values()) {
      rec.closeHandled = true;
      try {
        if (rec.pingTimer) {
          clearInterval(rec.pingTimer);
          rec.pingTimer = null;
        }
        if (rec.ws) rec.ws.terminate();
      } catch {}
    }
    session.upstreams.clear();
  });
}

// ---------------------------------------------------------------------------
// Server wiring
// ---------------------------------------------------------------------------
const server = http.createServer({}, (req, res) => {
  if (!requestAllowed(req)) {
    sendJson(res, 403, { error: 'forbidden' });
    return;
  }
  handleHttp(req, res).catch((err) => {
    if (!res.headersSent && !res.destroyed) sendJson(res, 502, { error: 'gateway_error' });
    else if (!req.socket.destroyed) {
      try {
        req.socket.destroy();
      } catch {}
    }
    log(`http error: ${err && (err.code || err.message)}`);
  });
});
server.on('clientError', (err, socket) => {
  socket.on('error', () => {});
  try {
    socket.destroy();
  } catch {}
});
server.on('error', (err) => {
  console.error(`[gateway] server error: ${err.code || err.message}`);
  process.exit(1);
});

const wss = new WebSocketServer({ noServer: true, maxPayload: MAX_BODY });
wss.on('error', (err) => log(`wss error: ${err && (err.code || err.message)}`));

server.on('upgrade', (req, socket, head) => {
  socket.on('error', () => {});
  if (!requestAllowed(req)) {
    try {
      socket.end('HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n');
    } catch {}
    try {
      socket.destroy();
    } catch {}
    return;
  }
  try {
    wss.handleUpgrade(req, socket, head, (ws) => {
      ws.on('error', () => {});
      try {
        handleClientWs(ws, req);
      } catch (err) {
        log(`ws handler error: ${err && (err.code || err.message)}`);
        try {
          ws.terminate();
        } catch {}
      }
    });
  } catch (err) {
    log(`upgrade error: ${err && (err.code || err.message)}`);
    try {
      socket.destroy();
    } catch {}
  }
});

function shutdown(signal) {
  if (stopping) return;
  stopping = true;
  if (probeTimer) clearTimeout(probeTimer);
  if (quotaTimer) clearInterval(quotaTimer);
  log(`received ${signal}, shutting down`);
  try {
    for (const client of wss.clients) {
      try {
        client.terminate();
      } catch {}
    }
    wss.close();
  } catch {}
  server.close(() => process.exit(0));
  const force = setTimeout(() => process.exit(0), 500);
  if (force.unref) force.unref();
}

process.on('SIGTERM', () => shutdown('SIGTERM'));
process.on('SIGINT', () => shutdown('SIGINT'));
process.on('unhandledRejection', (err) => {
  log(`unhandledRejection: ${err && (err.code || err.message || String(err))}`);
});
process.on('uncaughtException', (err) => {
  log(`uncaughtException: ${err && (err.code || err.message || String(err))}`);
  process.exit(1);
});

(async () => {
  refreshApiKey(true);
  try {
    await probeRound();
  } catch (err) {
    log(`initial probe error: ${err.message}`);
  }
  try {
    refreshQuotaCooldowns();
  } catch (err) {
    log(`initial quota cooldown error: ${err && err.message}`);
  }
  quotaTimer = setInterval(() => {
    try {
      refreshQuotaCooldowns();
    } catch (err) {
      log(`quota cooldown error: ${err && err.message}`);
    }
  }, 30_000);
  if (quotaTimer.unref) quotaTimer.unref();
  server.listen(listenPort, listenHost, () => {
    log(
      `listening ${listenHost}:${listenPort} backends=${backends
        .map((b) => `${b.name}@${b.host}:${b.port}`)
        .join(',')}${fallback ? ` fallback=${fallback.name}@${fallback.host}:${fallback.port}` : ''}`,
    );
  });
})();
