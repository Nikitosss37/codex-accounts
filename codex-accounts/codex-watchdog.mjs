// Сторож Codex-аккаунтов для Linux — аналог router-watchdog.ps1.
//
// 1) Каждые 20 с проверяет, слушает ли роутер пула порт 7481; если мёртв —
//    поднимает его через codex-app-router.js (через прокси из proxy.json).
// 2) Каждые ~2 мин гоняет «codex-multi-auth limits --json --refresh» и синхронизирует
//    десктопный auth.json: если текущая идентичность выжжена (любое окно 100%)
//    или заблокирована — подменяет токены на самый живой аккаунт пула
//    (учитываются оба окна: 5h и недельный лимит).
//
// Конфигурация — в codex-watchdog.config.json рядом со скриптом (создаёт install.sh):
//   { "routerScript": "...", "cli": "...", "node": "...", "identityToken": "..." }
// Лог: ~/.codex/multi-auth/app-bind/codex-watchdog.log

import { spawn, spawnSync } from "node:child_process";
import {
  existsSync, readFileSync, appendFileSync, mkdirSync, openSync, readdirSync,
  statSync, chmodSync, renameSync, unlinkSync, closeSync, writeSync, fsyncSync,
} from "node:fs";
import { basename, dirname, join } from "node:path";
import { homedir } from "node:os";
import { fileURLToPath } from "node:url";
import net from "node:net";

const HERE = dirname(fileURLToPath(import.meta.url));
const HOME = homedir();
const MULTI_AUTH_DIR = join(HOME, ".codex", "multi-auth");
const APP_BIND_DIR = join(MULTI_AUTH_DIR, "app-bind");
const STATUS_PATH = join(APP_BIND_DIR, "runtime-rotation-app-bind-status.json");
const STATE_PATH = join(APP_BIND_DIR, "runtime-rotation-app-bind.json");
const ROUTER_LOG = join(APP_BIND_DIR, "runtime-rotation-app-router.log");
const WATCHDOG_LOG = join(APP_BIND_DIR, "codex-watchdog.log");
const ACCOUNTS_DIR = process.env.CODEX_ACCOUNTS_DIR || join(HOME, "Documents", "project", "codex-accounts");
const PROXY_FILE = join(ACCOUNTS_DIR, "proxy.json");
const BANNER_SCRIPT = join(ACCOUNTS_DIR, "banner-watchdog.mjs");
const BANNER_LOG = join(ACCOUNTS_DIR, "banner-watchdog.log");
const AUTH_PATH = join(HOME, ".codex", "auth.json");
const STORE_PATH = join(MULTI_AUTH_DIR, "openai-codex-accounts.json");

const LOOP_MS = 20_000;
const REFRESH_EVERY = 6; // 6 x 20 s ≈ 2 мин
const DEFAULT_ROUTER_PORT = 7481;
let PORT = DEFAULT_ROUTER_PORT;
const RELAY_HOST = "127.0.0.1";
const RELAY_PORT = 17890;
const LOG_MAX_BYTES = 1024 * 1024;

mkdirSync(APP_BIND_DIR, { recursive: true });

function sanitizeLog(msg) {
  return String(msg)
    .replace(/(\b[a-z][a-z0-9+.-]*:\/\/)[^/\s@]+@/gi, "$1***@")
    .replace(/\b(password|passwd|secret|token|authorization)\s*[=:]\s*\S+/gi, "$1=***");
}

function log(msg) {
  try {
    try {
      const st = statSync(WATCHDOG_LOG);
      if (st.size > LOG_MAX_BYTES) {
        const backup = WATCHDOG_LOG + ".1";
        try { unlinkSync(backup); } catch {}
        renameSync(WATCHDOG_LOG, backup);
        try { chmodSync(backup, 0o600); } catch {}
      }
    } catch {}
    const line = `${new Date().toISOString()} ${sanitizeLog(msg)}\n`;
    appendFileSync(WATCHDOG_LOG, line, { encoding: "utf8", mode: 0o600 });
    try { chmodSync(WATCHDOG_LOG, 0o600); } catch {}
  } catch {}
}

function readJson(path) {
  try {
    const raw = readFileSync(path, "utf8").replace(/^\uFEFF/, "");
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

// ---- прокси ----
async function proxyEnv() {
  const env = { ...process.env };
  // PATH для systemd-сессии: бинарники codex/node лежат в ~/.local, а systemd
  // даёт урезанный PATH. Без них роутер не может определить версию codex CLI —
  // каталог моделей (/v1/models, «настройки рабочей области») падает в 503.
  const extraBin = [join(HOME, ".local", "bin"), join(HOME, ".local", "node", "bin")];
  env.PATH = [...extraBin, env.PATH || ""].filter(Boolean).join(":");
  // Явный путь к codex: резолвер версии использует этот override в первую очередь.
  env.CODEX_MULTI_AUTH_REAL_CODEX_BIN = join(HOME, ".local", "bin", "codex");
  // Локальный релей сам подставляет Proxy-Authorization — креды в env не нужны.
  if (await portListening(RELAY_PORT, RELAY_HOST)) {
    env.HTTPS_PROXY = `http://${RELAY_HOST}:${RELAY_PORT}`;
    env.HTTP_PROXY = env.HTTPS_PROXY;
    env.NO_PROXY = "localhost,127.0.0.1,::1";
  } else {
    // Fallback: собираем прокси из proxy.json, экранируя логин/пароль.
    const pj = readJson(PROXY_FILE);
    if (pj && pj.server) {
      const s = String(pj.server).replace(/^https?:\/\//, "");
      const user = pj.username != null ? encodeURIComponent(String(pj.username)) : "";
      const pass = pj.password != null ? encodeURIComponent(String(pj.password)) : "";
      const auth = user || pass ? `${user}:${pass}@` : "";
      env.HTTPS_PROXY = `http://${auth}${s}`;
      env.HTTP_PROXY = env.HTTPS_PROXY;
      env.NO_PROXY = "localhost,127.0.0.1,::1";
    }
  }
  return env;
}

// ---- конфиг ----
function loadConfig() {
  const cfgPath = join(HERE, "codex-watchdog.config.json");
  let cfg = readJson(cfgPath) || {};
  if (!cfg.node) {
    try {
      cfg.node = process.execPath;
    } catch {
      cfg.node = "node";
    }
  }
  if (!cfg.routerScript) {
    // Пытаемся найти пакет codex-multi-auth стандартными путями.
    const candidates = [
      join(HOME, ".local", "node", "lib", "node_modules", "codex-multi-auth", "scripts", "codex-app-router.js"),
      join(HOME, ".local", "npm", "lib", "node_modules", "codex-multi-auth", "scripts", "codex-app-router.js"),
      "/usr/local/lib/node_modules/codex-multi-auth/scripts/codex-app-router.js",
      "/usr/lib/node_modules/codex-multi-auth/scripts/codex-app-router.js",
    ];
    for (const c of candidates) {
      if (existsSync(c)) {
        cfg.routerScript = c;
        break;
      }
    }
  }
  if (!cfg.cli) {
    const cliCandidates = [
      join(HOME, ".local", "node", "bin", "codex-multi-auth"),
      join(HOME, ".local", "npm", "bin", "codex-multi-auth"),
      "/usr/local/bin/codex-multi-auth",
      "/usr/bin/codex-multi-auth",
    ];
    for (const c of cliCandidates) {
      if (existsSync(c)) {
        cfg.cli = c;
        break;
      }
    }
  }
  if (!cfg.identityToken) {
    const st = readJson(STATE_PATH);
    if (st && st.identityToken) cfg.identityToken = st.identityToken;
  }
  return cfg;
}

// ---- роутер ----
function portListening(port, host = "127.0.0.1") {
  return new Promise((resolve) => {
    const sock = net.connect({ host, port });
    const done = (ok) => {
      sock.destroy();
      resolve(ok);
    };
    sock.setTimeout(1500);
    sock.on("connect", () => done(true));
    sock.on("error", () => done(false));
    sock.on("timeout", () => done(false));
  });
}

async function startRouter(cfg) {
  if (!cfg.routerScript || !existsSync(cfg.routerScript)) {
    log(`router script not found (config: ${cfg.routerScript || "none"})`);
    return;
  }
  const args = [
    cfg.routerScript,
    "--port", String(PORT),
    "--status", STATUS_PATH,
    "--state", STATE_PATH,
    "--log", ROUTER_LOG,
    "--max-log-bytes", "1048576",
  ];
  if (cfg.identityToken) args.push("--identity-token", cfg.identityToken);
  const env = await proxyEnv();
  env.NODE_USE_ENV_PROXY = "1";
  let logFd = "ignore";
  try {
    logFd = openSync(ROUTER_LOG, "a");
  } catch {}
  const child = spawn(cfg.node || "node", args, {
    env,
    detached: true,
    stdio: ["ignore", logFd, logFd],
  });
  child.unref();
  lastRouterPid = child.pid;
  log(`router launched (pid ${child.pid})`);
}

// ---- десктоп-приложение и баннер-вотчдог ----
function procCmdlines() {
  const out = [];
  let pids;
  try {
    pids = readdirSync("/proc");
  } catch {
    return out;
  }
  for (const pid of pids) {
    if (!/^\d+$/.test(pid)) continue;
    try {
      const cmd = readFileSync(`/proc/${pid}/cmdline`, "utf8").replace(/\0/g, " ");
      if (cmd.trim()) out.push({ pid: Number(pid), cmd });
    } catch {}
  }
  return out;
}

function desktopAppRunning() {
  return procCmdlines().some((p) => /chatgpt/i.test(p.cmd) && !/codex-watchdog|banner-watchdog/.test(p.cmd));
}

function bannerWatcherRunning() {
  return procCmdlines().some((p) => p.cmd.includes("banner-watchdog.mjs"));
}

function ensureBannerWatcher() {
  if (!existsSync(BANNER_SCRIPT)) return;
  if (!desktopAppRunning()) return; // приложение не запущено — нечего чинить
  if (bannerWatcherRunning()) return;
  try {
    const outFd = openSync(BANNER_LOG, "a");
    const errFd = openSync(BANNER_LOG + ".err", "a");
    const child = spawn(process.execPath || "node", [BANNER_SCRIPT], {
      detached: true,
      stdio: ["ignore", outFd, errFd],
    });
    child.unref();
    log(`banner watcher launched (pid ${child.pid})`);
  } catch (e) {
    log(`banner watcher launch error: ${e.message}`);
  }
}

// ---- лимиты + auth.json ----
async function runLimits(cfg) {
  if (!cfg.cli) return null;
  const env = await proxyEnv();
  env.NODE_USE_ENV_PROXY = "1";
  try {
    const res = spawnSync(cfg.cli, ["limits", "--json", "--refresh"], {
      env,
      encoding: "utf8",
      timeout: 180_000,
      maxBuffer: 32 * 1024 * 1024,
    });
    if (res.status !== 0) {
      log(`limits refresh failed, exit=${res.status}`);
      return null;
    }
    return JSON.parse(res.stdout);
  } catch (e) {
    log(`limits refresh error: ${e.message}`);
    return null;
  }
}

function writeFileAtomic(path, data, mode = 0o600) {
  const dir = dirname(path);
  const tmp = join(
    dir,
    `.${basename(path)}.${process.pid}.${Date.now()}.${Math.random().toString(36).slice(2)}.tmp`,
  );
  let fd = -1;
  try {
    fd = openSync(tmp, "w", mode);
    writeSync(fd, data, null, "utf8");
    fsyncSync(fd);
    closeSync(fd);
    fd = -1;
    chmodSync(tmp, mode);
    renameSync(tmp, path);
    try {
      const dfd = openSync(dir, "r");
      try { fsyncSync(dfd); } finally { closeSync(dfd); }
    } catch {}
  } catch (e) {
    if (fd >= 0) {
      try { closeSync(fd); } catch {}
    }
    try { unlinkSync(tmp); } catch {}
    throw e;
  }
}

function quotaUsedPercent(q, windowName) {
  const w = q && q[windowName];
  if (!w) return null;
  const n = Number(w.usedPercent);
  return Number.isFinite(n) ? n : null;
}

function quotaExhausted(q) {
  if (!q) return false;
  const p = quotaUsedPercent(q, "primary");
  const s = quotaUsedPercent(q, "secondary");
  return (p !== null && p >= 100) || (s !== null && s >= 100);
}

function toTimestampMs(v) {
  if (v === null || v === undefined || v === "") return null;
  if (typeof v === "number") return Number.isFinite(v) ? v : null;
  const n = Number(v);
  if (Number.isFinite(n)) return n;
  const d = Date.parse(String(v));
  return Number.isFinite(d) ? d : null;
}

function accountBlocked(acc, nowMs) {
  if (!acc) return true;
  if (acc.enabled === false || acc.disabled === true) return true;
  if (acc.cooldownReason) return true;
  const cd = toTimestampMs(acc.coolingDownUntil);
  if (cd !== null && cd > nowMs) return true;
  if (acc.authInvalidatedAt) {
    const inv = toTimestampMs(acc.authInvalidatedAt);
    if (inv === null || inv > 0) return true;
  }
  return false;
}

function syncDesktopAuth(limitsJson) {
  try {
    const auth = readJson(AUTH_PATH);
    const store = readJson(STORE_PATH);
    if (!auth || !store || !Array.isArray(store.accounts)) return;
    const curEmail = (auth.email || "").toLowerCase().trim();
    if (!curEmail) return;
    const curIdx = store.accounts.findIndex(
      (a) => (a.email || "").toLowerCase().trim() === curEmail,
    );
    if (curIdx < 0) return; // идентичность не из пула — не трогаем

    const limitAccounts = limitsJson && Array.isArray(limitsJson.accounts)
      ? limitsJson.accounts
      : [];
    const findQuota = (idx) =>
      limitAccounts.find((a) => a && Number(a.index) === idx)?.quota || null;
    const nowMs = Date.now();
    const curAcc = store.accounts[curIdx];
    const curQuota = findQuota(curIdx);
    const curBlocked = accountBlocked(curAcc, nowMs);
    const curExhausted = quotaExhausted(curQuota);
    if (!curBlocked && !curExhausted) return; // аккаунт в порядке — нечего делать

    // Лучший включённый и не заблокированный аккаунт: оба окна (5h и неделя)
    // должны быть < 100; выбираем минимальный худший из двух лимитов.
    let bestIdx = -1;
    let bestScore = Infinity;
    let bestTotal = Infinity;
    let bestPrimary = null;
    let bestSecondary = null;
    for (let i = 0; i < store.accounts.length; i++) {
      if (i === curIdx) continue;
      const acc = store.accounts[i];
      if (accountBlocked(acc, nowMs)) continue;
      const q = findQuota(i);
      if (!q || !q.primary) continue;
      const p = quotaUsedPercent(q, "primary");
      if (p === null || p >= 100) continue;
      let s = 0;
      if (q.secondary) {
        const sec = quotaUsedPercent(q, "secondary");
        if (sec === null || sec >= 100) continue;
        s = sec;
      }
      const score = Math.max(p, s);
      const total = p + s;
      if (score < bestScore || (score === bestScore && total < bestTotal)) {
        bestScore = score;
        bestTotal = total;
        bestIdx = i;
        bestPrimary = p;
        bestSecondary = q.secondary ? s : null;
      }
    }
    if (bestIdx < 0) return; // все выжжены/заблокированы — ждём сброса

    const target = store.accounts[bestIdx];
    if (!target || !target.accessToken || !target.refreshToken) return;

    const targetEmail = String(target.email || "");
    const curTokens = auth.tokens || {};
    const identityChanged =
      targetEmail.toLowerCase().trim() !== curEmail ||
      (target.accountId &&
        String(target.accountId) !== String(curTokens.account_id || ""));
    auth.email = target.email;
    auth.auth_mode = "chatgpt";
    auth.OPENAI_API_KEY = null;
    if (!auth.tokens) auth.tokens = {};
    auth.tokens.access_token = target.accessToken;
    auth.tokens.refresh_token = target.refreshToken;
    // id_token берём только из target.idToken. В сторе его обычно нет:
    // accessToken в id_token класть нельзя, а оставлять id_token от прошлой
    // личности при смене аккаунта — тем более (удаляем).
    if (typeof target.idToken === "string" && target.idToken.trim()) {
      auth.tokens.id_token = target.idToken;
    } else if (identityChanged) {
      delete auth.tokens.id_token;
    }
    if (target.accountId) {
      auth.tokens.account_id = target.accountId;
    } else if (identityChanged) {
      delete auth.tokens.account_id;
    }
    const owner = target.loginOwnerId || target.login_owner_id;
    if (owner) {
      auth.tokens.login_owner_id = owner;
    } else if (identityChanged) {
      delete auth.tokens.login_owner_id;
    }
    const prov = target.oauthProvenance || target.oauth_provenance;
    if (prov && typeof prov === "object") {
      auth.tokens.oauth_provenance = prov;
    } else if (identityChanged) {
      delete auth.tokens.oauth_provenance;
    }
    if (target.expiresAt !== undefined && target.expiresAt !== null) {
      const ts = Number(target.expiresAt);
      const d = new Date(ts);
      if (Number.isFinite(ts) && ts > 0 && !Number.isNaN(d.getTime())) {
        auth.last_refresh = d.toISOString();
      }
    }
    writeFileAtomic(AUTH_PATH, JSON.stringify(auth, null, 2) + "\n", 0o600);
    const curP = quotaUsedPercent(curQuota, "primary");
    const curS = quotaUsedPercent(curQuota, "secondary");
    log(
      `auth.json synced: ${curAcc.email} (5h=${curP ?? "?"}%, 7d=${curS ?? "?"}%) -> ` +
        `${target.email} (5h=${bestPrimary ?? "?"}%, 7d=${bestSecondary ?? "?"}%)`,
    );
  } catch (e) {
    log(`auth sync error: ${e.message}`);
  }
}

// ---- главный цикл ----
function resolveRouterPort(cfg) {
  const raw = process.env.CODEX_ROUTER_PORT ?? (cfg && cfg.routerPort);
  if (raw !== undefined && raw !== null && String(raw).trim() !== "") {
    const n = Number(raw);
    if (Number.isInteger(n) && n > 0 && n <= 65535) return n;
  }
  return DEFAULT_ROUTER_PORT;
}

const cfg = loadConfig();
PORT = resolveRouterPort(cfg);
let lastRouterPid = 0;
log(
  `watchdog started, port=${PORT}, cli=${cfg.cli || "NOT FOUND"}, router=${cfg.routerScript || "NOT FOUND"}`,
);

let loopCount = 0;
let firstRefreshLogged = false;
let running = false;

async function tick() {
  if (running) {
    log("tick skipped: previous tick still running");
    return;
  }
  running = true;
  try {
    try {
      if (!(await portListening(PORT))) {
        log("router down -> restart");
        await startRouter(cfg);
        await new Promise((r) => setTimeout(r, 15_000));
        if (await portListening(PORT)) {
          log(`router restarted OK (pid ${lastRouterPid || "?"})`);
        } else {
          log("router STILL down after restart");
        }
      }
    } catch (e) {
      log(`watchdog error: ${e.message}`);
    }

    loopCount++;
    if (loopCount % REFRESH_EVERY === 0) {
      const limits = await runLimits(cfg);
      if (limits) {
        if (!firstRefreshLogged) {
          firstRefreshLogged = true;
          log("limits refresh ok (first)");
        }
        syncDesktopAuth(limits);
      }
    }

    ensureBannerWatcher();
  } catch (e) {
    log(`watchdog error: ${e.message}`);
  } finally {
    running = false;
  }
}

async function loop() {
  try {
    await tick();
  } finally {
    setTimeout(loop, LOOP_MS);
  }
}

loop();
