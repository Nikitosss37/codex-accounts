#!/usr/bin/env python3
"""Idempotently patch codex-multi-auth proxy-fetch.js so each upstream request
uses the proxy of the account whose Bearer token is in the Authorization header.

Targets (macOS/Ubuntu/Windows):
  $HOME/.local/node/lib/node_modules/codex-multi-auth/dist/lib/request/proxy-fetch.js
  $HOME/.local/npm/lib/node_modules/codex-multi-auth/dist/lib/request/proxy-fetch.js
  global npm root (resolved via `npm root -g` when available)
  (override via argv[1])

A one-time backup of the original file is kept next to it as proxy-fetch.js.orig.
Re-running the script on an already patched file does nothing.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

def default_target():
    home = Path(os.environ.get("HOME") or Path.home())
    rel = Path("node_modules/codex-multi-auth/dist/lib/request/proxy-fetch.js")
    candidates = [
        home / ".local/node/lib" / rel,
        home / ".local/npm/lib" / rel,
        Path("/opt/homebrew/lib") / rel,
        Path("/usr/local/lib") / rel,
        home / ".npm-global/lib" / rel,
    ]
    npm_prefix = os.environ.get("NPM_CONFIG_PREFIX")
    if npm_prefix:
        candidates.append(Path(npm_prefix) / "lib" / rel)
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "npm" / rel)
    candidates.append(home / "AppData/Roaming/npm" / rel)
    npm = shutil.which("npm")
    if npm:
        try:
            proc = subprocess.run(
                [npm, "root", "-g"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            root = (proc.stdout or "").strip()
            if proc.returncode == 0 and root:
                candidates.insert(0, Path(root) / "codex-multi-auth/dist/lib/request/proxy-fetch.js")
        except Exception:
            pass
    for path in candidates:
        if path.is_file():
            return str(path)
    return str(candidates[0])
MARKER = "PER_ACCOUNT_PROXY_PATCH"

IMPORT_ANCHOR = 'import { fetch as undiciFetch } from "undici";'
FUNC_ANCHOR = "export function fetchWithProxy(input, init) {"

NEW_IMPORTS = '''import { readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { fetch as undiciFetch, ProxyAgent } from "undici";'''

HELPERS = '''// PER_ACCOUNT_PROXY_PATCH: route each upstream request through the proxy of
// the account whose Bearer token is present in the Authorization header.
// Config: <dir>/account-proxies.json (email -> proxy url) and
// <dir>/openai-codex-accounts.json (accounts[].email + accessToken).
const perAccountProxyDispatchers = new Map();
let perAccountProxyCache = {
    signature: null,
    tokenToProxyUrl: new Map(),
};
function getPerAccountProxyDir() {
    const override = process.env.CODEX_MULTI_AUTH_DIR;
    if (typeof override === "string" && override.trim()) {
        return override.trim();
    }
    return join(homedir(), ".codex", "multi-auth");
}
function getFileSignature(path) {
    try {
        const stats = statSync(path);
        return `${stats.mtimeMs}:${stats.size}`;
    } catch {
        return "missing";
    }
}
function normalizeEmail(email) {
    return typeof email === "string" ? email.trim().toLowerCase() : "";
}
function loadTokenProxyMap() {
    const dir = getPerAccountProxyDir();
    const proxiesPath = join(dir, "account-proxies.json");
    const accountsPath = join(dir, "openai-codex-accounts.json");
    const signature = `${proxiesPath}|${getFileSignature(proxiesPath)}|${accountsPath}|${getFileSignature(accountsPath)}`;
    if (perAccountProxyCache.signature === signature) {
        return perAccountProxyCache.tokenToProxyUrl;
    }
    const tokenToProxyUrl = new Map();
    try {
        const proxiesRaw = JSON.parse(readFileSync(proxiesPath, "utf8"));
        const accountsRaw = JSON.parse(readFileSync(accountsPath, "utf8"));
        const emailToProxy = new Map();
        if (proxiesRaw && typeof proxiesRaw === "object" && !Array.isArray(proxiesRaw)) {
            for (const [key, value] of Object.entries(proxiesRaw)) {
                if (key.startsWith("_")) {
                    continue;
                }
                if (typeof value !== "string") {
                    continue;
                }
                const email = normalizeEmail(key);
                const proxyUrl = value.trim();
                if (!email || !proxyUrl) {
                    continue;
                }
                emailToProxy.set(email, proxyUrl);
            }
        }
        const accounts = Array.isArray(accountsRaw)
            ? accountsRaw
            : Array.isArray(accountsRaw?.accounts)
                ? accountsRaw.accounts
                : [];
        for (const account of accounts) {
            if (!account || typeof account !== "object") {
                continue;
            }
            const email = normalizeEmail(account.email);
            const accessToken = typeof account.accessToken === "string"
                ? account.accessToken.trim()
                : "";
            if (!email || !accessToken) {
                continue;
            }
            const proxyUrl = emailToProxy.get(email);
            if (proxyUrl) {
                tokenToProxyUrl.set(accessToken, proxyUrl);
            }
        }
    } catch {
        // Ignore read/parse errors; fall back to default proxy behavior.
    }
    perAccountProxyCache = { signature, tokenToProxyUrl };
    return tokenToProxyUrl;
}
function extractBearerToken(input, init) {
    const headers = init?.headers ??
        (input && typeof input === "object" && "headers" in input
            ? input.headers
            : undefined);
    if (!headers) {
        return null;
    }
    const parseValue = (value) => {
        if (typeof value !== "string") {
            return null;
        }
        const match = value.match(/^\\s*Bearer\\s+(\\S+)/i);
        return match ? match[1] : null;
    };
    if (typeof headers.get === "function") {
        return parseValue(headers.get("authorization"));
    }
    if (Array.isArray(headers)) {
        for (const entry of headers) {
            if (!Array.isArray(entry) || entry.length < 2) {
                continue;
            }
            if (String(entry[0]).toLowerCase() !== "authorization") {
                continue;
            }
            const token = parseValue(String(entry[1]));
            if (token) {
                return token;
            }
        }
        return null;
    }
    if (typeof headers === "object") {
        for (const [key, value] of Object.entries(headers)) {
            if (key.toLowerCase() !== "authorization") {
                continue;
            }
            const raw = Array.isArray(value) ? value[0] : value;
            const token = parseValue(typeof raw === "string" ? raw : "");
            if (token) {
                return token;
            }
        }
    }
    return null;
}
function isLoopbackDestination(url) {
    try {
        const parsed = new URL(url);
        const hostname = parsed.hostname.replace(/^\\[|\\]$/g, "").toLowerCase();
        return (hostname === "localhost" ||
            hostname.endsWith(".localhost") ||
            hostname === "::1" ||
            hostname.startsWith("127.") ||
            hostname.startsWith("::ffff:127."));
    } catch {
        return true;
    }
}
function getPerAccountProxyDispatcher(proxyUrl) {
    const existing = perAccountProxyDispatchers.get(proxyUrl);
    if (existing) {
        return existing;
    }
    const dispatcher = new ProxyAgent({ uri: proxyUrl, allowH2: false });
    perAccountProxyDispatchers.set(proxyUrl, dispatcher);
    return dispatcher;
}
function resolvePerAccountProxyUrl(url, input, init) {
    if (isLoopbackDestination(url)) {
        return undefined;
    }
    const bearer = extractBearerToken(input, init);
    if (!bearer) {
        return undefined;
    }
    const proxyUrl = loadTokenProxyMap().get(bearer);
    return proxyUrl || undefined;
}
'''

NEW_FETCH = '''export function fetchWithProxy(input, init) {
    const url = extractRequestUrl(input);
    const perAccountProxyUrl = resolvePerAccountProxyUrl(url, input, init);
    const initWithPerAccountProxy = perAccountProxyUrl &&
        !init?.dispatcher &&
        !init?.agent
        ? { ...(init ?? {}), dispatcher: getPerAccountProxyDispatcher(perAccountProxyUrl) }
        : init;
    const proxiedInit = applyProxyCompatibleInit(url, initWithPerAccountProxy);
    const currentGlobalFetch = globalThis.fetch;
    const baseFetch = overrideFetch ??
        (currentGlobalFetch !== initialGlobalFetch || !isPlatformFetch(currentGlobalFetch)
            ? currentGlobalFetch
            : proxiedInit.dispatcher
                ? undiciFetch
                : currentGlobalFetch);
    return baseFetch(input, proxiedInit);
}
'''


def main() -> int:
    target = sys.argv[1] if len(sys.argv) > 1 else default_target()
    if not os.path.isfile(target):
        print(f"target not found: {target}")
        return 1
    with open(target, "r", encoding="utf-8") as fh:
        source = fh.read()

    if MARKER in source:
        print(f"already patched: {target}")
        return 0

    if IMPORT_ANCHOR not in source:
        print("unexpected proxy-fetch.js: import anchor not found")
        return 2
    if FUNC_ANCHOR not in source:
        print("unexpected proxy-fetch.js: fetchWithProxy anchor not found")
        return 2

    backup = target + ".orig"
    if not os.path.exists(backup):
        shutil.copy2(target, backup)
        print(f"backup created: {backup}")

    patched = source.replace(IMPORT_ANCHOR, NEW_IMPORTS, 1)
    func_index = patched.index(FUNC_ANCHOR)
    patched = patched[:func_index] + HELPERS + NEW_FETCH

    with open(target, "w", encoding="utf-8") as fh:
        fh.write(patched)
    mode = os.stat(target).st_mode
    os.chmod(target, mode)
    print(f"patched: {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
