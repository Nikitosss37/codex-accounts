#!/usr/bin/env bash
# Установка Codex-аккаунтов на Ubuntu (однократно).
#
# Что делает:
#   1. Node.js >= 22.19 (если нет или старый — ставит официальный тарбол в ~/.local/node, без sudo).
#   2. Пакет codex-multi-auth (npm install -g).
#   3. Копирует аккаунты, секреты и скрипты в ~/.codex и ~/Documents/project/codex-accounts
#      (существующие аккаунты/секреты/config.toml НЕ затирает — можно перезапускать сколько угодно).
#   4. Ставит systemd user-службы: роутер пула (порт 45857), локальный релей прокси (17890),
#      banner-watchdog, codex-monitor и codex-auth-sync; старый codex-watchdog (порт 7481) отключает.
#   5. Ставит обёртку ~/.local/bin/chatgpt (релей + выбор версии приложения) и автозапуск GUI.
#
# Запуск:  bash install.sh
set -euo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOME_DIR="$HOME"
CODEX_DIR="$HOME_DIR/.codex"
MULTI_AUTH_DIR="$CODEX_DIR/multi-auth"
STATE_DIR="$HOME_DIR/.local/state/codex-multi-auth"
APP_BIND_DIR="$STATE_DIR/app-bind"
CONFIG_MULTI_DIR="$HOME_DIR/.config/codex-multi-auth"
ENV_FILE="$CONFIG_MULTI_DIR/env"
VERSION_DIR="$HOME_DIR/.config/codex-accounts"
VERSION_FILE="$VERSION_DIR/codex-app-version"
WRAPPER="$HOME_DIR/.local/bin/chatgpt"
ACCOUNTS_DIR="${CODEX_ACCOUNTS_DIR:-$HOME_DIR/Documents/project/codex-accounts}"
USER_DIR_NAME="$(id -un)"
UID_NUM="$(id -u)"

NODE_MAJOR_MIN=22
NODE_MINOR_MIN=19
NODE_DIST_VERSION="v22.24.0"
ROUTER_PORT=45857
RELAY_PORT=17890

PYTHON_BIN="$(command -v python3 || true)"
HAVE_PYTHON=0
if [ -n "$PYTHON_BIN" ] && [ -x "$PYTHON_BIN" ]; then
  HAVE_PYTHON=1
fi

# XDG/DBus для systemctl --user и запуска GUI из установщика.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$UID_NUM}"
DBUS_ADDR="${DBUS_SESSION_BUS_ADDRESS:-unix:path=/run/user/$UID_NUM/bus}"
if [ -n "${DISPLAY:-}" ]; then
  DISPLAY_VALUE="$DISPLAY"
elif [ -e /tmp/.X11-unix/X1 ]; then
  DISPLAY_VALUE=":1"
elif [ -e /tmp/.X11-unix/X0 ]; then
  DISPLAY_VALUE=":0"
else
  DISPLAY_VALUE=":1"
fi

say() { printf '\n=== %s ===\n' "$1"; }

# ---- 1. Node.js ----
say "Node.js"
# Если уже есть локальный Node в ~/.local/node — он приоритетнее системного.
if [ -x "$HOME_DIR/.local/node/bin/node" ]; then
  export PATH="$HOME_DIR/.local/node/bin:$PATH"
fi
NODE_BIN="$(command -v node || true)"
NEED_NODE_INSTALL=0
if [ -z "$NODE_BIN" ]; then
  NEED_NODE_INSTALL=1
else
  NODE_VER_RAW="$("$NODE_BIN" -v 2>/dev/null || true)"
  NODE_VER="${NODE_VER_RAW#v}"
  NODE_MAJOR="${NODE_VER%%.*}"
  case "$NODE_MAJOR" in
    ''|*[!0-9]*)
      NEED_NODE_INSTALL=1
      ;;
    *)
      NODE_REST="${NODE_VER#*.}"
      NODE_MINOR="${NODE_REST%%.*}"
      case "$NODE_MINOR" in
        ''|*[!0-9]*) NODE_MINOR=0 ;;
      esac
      if [ "$NODE_MAJOR" -lt "$NODE_MAJOR_MIN" ]; then
        NEED_NODE_INSTALL=1
      elif [ "$NODE_MAJOR" -eq "$NODE_MAJOR_MIN" ] && [ "$NODE_MINOR" -lt "$NODE_MINOR_MIN" ]; then
        NEED_NODE_INSTALL=1
      fi
      ;;
  esac
fi

if [ "$NEED_NODE_INSTALL" = "1" ]; then
  echo "Node.js >= ${NODE_MAJOR_MIN}.${NODE_MINOR_MIN} не найден — ставлю $NODE_DIST_VERSION в ~/.local/node"
  ARCH="$(uname -m)"
  case "$ARCH" in
    x86_64) NODE_ARCH="x64" ;;
    aarch64|arm64) NODE_ARCH="arm64" ;;
    *) echo "Неизвестная архитектура $ARCH — поставьте Node.js вручную и повторите"; exit 1 ;;
  esac
  NODE_HOME="$HOME_DIR/.local/node"
  TMP_TGZ="$(mktemp --suffix=.tar.xz /tmp/node-XXXXXX)"
  NODE_TGZ_URL="https://nodejs.org/dist/${NODE_DIST_VERSION}/node-${NODE_DIST_VERSION}-linux-${NODE_ARCH}.tar.xz"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$NODE_TGZ_URL" -o "$TMP_TGZ"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "$TMP_TGZ" "$NODE_TGZ_URL"
  else
    python3 - "$NODE_TGZ_URL" "$TMP_TGZ" <<'PY'
import sys, urllib.request
urllib.request.urlretrieve(sys.argv[1], sys.argv[2])
PY
  fi
  mkdir -p "$NODE_HOME"
  tar -xJf "$TMP_TGZ" -C "$NODE_HOME" --strip-components=1
  rm -f "$TMP_TGZ"
  NODE_BIN="$NODE_HOME/bin/node"
  # PATH для будущих сессий.
  PROFILE_LINE='export PATH="$HOME/.local/node/bin:$PATH"'
  for RC in "$HOME_DIR/.profile" "$HOME_DIR/.bashrc"; do
    touch "$RC"
    grep -qF "$PROFILE_LINE" "$RC" || echo "$PROFILE_LINE" >> "$RC"
  done
  export PATH="$NODE_HOME/bin:$PATH"
  hash -r 2>/dev/null || true
  echo "Node.js установлен: $("$NODE_BIN" -v)"
else
  echo "Node.js уже есть: $("$NODE_BIN" -v) ($NODE_BIN)"
fi
NPM_BIN="$(dirname "$NODE_BIN")/npm"

# ---- 2. codex-multi-auth ----
say "Пакет codex-multi-auth"
if command -v codex-multi-auth >/dev/null 2>&1 || [ -x "$(dirname "$NODE_BIN")/codex-multi-auth" ]; then
  echo "Уже установлен — пропускаю"
else
  NPM_PREFIX="$("$NPM_BIN" config get prefix 2>/dev/null || echo /usr/local)"
  if [ ! -w "$NPM_PREFIX/lib/node_modules" ] 2>/dev/null; then
    "$NPM_BIN" config set prefix "$HOME_DIR/.local/npm"
    export PATH="$HOME_DIR/.local/npm/bin:$PATH"
    echo "npm перенаправлен в ~/.local/npm (без sudo)"
  fi
  "$NPM_BIN" install -g codex-multi-auth
  hash -r 2>/dev/null || true
  echo "Установлен: $(codex-multi-auth --version 2>/dev/null || echo ok)"
fi

NPM_ROOT="$("$NPM_BIN" root -g 2>/dev/null || true)"
if [ -z "$NPM_ROOT" ]; then
  NPM_ROOT="$HOME_DIR/.local/node/lib/node_modules"
fi
ROUTER_SCRIPT="$NPM_ROOT/codex-multi-auth/scripts/codex-app-router.js"
if [ ! -f "$ROUTER_SCRIPT" ] && [ -f "$HOME_DIR/.local/node/lib/node_modules/codex-multi-auth/scripts/codex-app-router.js" ]; then
  ROUTER_SCRIPT="$HOME_DIR/.local/node/lib/node_modules/codex-multi-auth/scripts/codex-app-router.js"
fi
CLI_BIN="$(command -v codex-multi-auth || true)"
if [ -z "$CLI_BIN" ]; then
  CLI_BIN="$HOME_DIR/.local/npm/bin/codex-multi-auth"
fi
if [ -z "$CLI_BIN" ]; then
  CLI_BIN="$(dirname "$NODE_BIN")/codex-multi-auth"
fi
if [ ! -f "$ROUTER_SCRIPT" ]; then
  echo "ВНИМАНИЕ: не нашёл $ROUTER_SCRIPT — проверьте установку пакета"
fi

NODE_BIN_DIR="$(dirname "$NODE_BIN")"
USER_BIN_DIR="$HOME_DIR/.local/npm/bin"
GUI_PATH="$ACCOUNTS_DIR/codex-accounts-gui"
PATH_FOR_DESKTOP="$NODE_BIN_DIR:$HOME_DIR/.local/bin:$USER_BIN_DIR:/usr/local/bin:/usr/bin:/bin"

# ---- 3. Данные и секреты ----
say "Аккаунты и данные"
mkdir -p "$CODEX_DIR" "$MULTI_AUTH_DIR" "$STATE_DIR" "$APP_BIND_DIR" \
  "$ACCOUNTS_DIR" "$CONFIG_MULTI_DIR" "$VERSION_DIR" "$HOME_DIR/.local/bin"
chmod 700 "$ACCOUNTS_DIR" "$MULTI_AUTH_DIR" "$STATE_DIR" "$APP_BIND_DIR" \
  "$CONFIG_MULTI_DIR" "$VERSION_DIR" 2>/dev/null || true

# Копирование секрета/конфига только если файла ещё нет; существующий
# обычный файл не трогаем, а символическую ссылку заменяем обычным файлом.
install_secret_if_absent() {
  # install_secret_if_absent <источник> <приёмник> [режим]
  _src="$1"
  _dst="$2"
  _mode="${3:-600}"
  if [ ! -f "$_src" ]; then
    if [ -L "$_dst" ] && [ -r "$_dst" ] && [ -s "$_dst" ]; then
      _tmp="${_dst}.tmp.$$"
      if cp -L "$_dst" "$_tmp" 2>/dev/null; then
        chmod "$_mode" "$_tmp" 2>/dev/null || true
        mv -f "$_tmp" "$_dst"
        chmod "$_mode" "$_dst" 2>/dev/null || true
        echo "  заменена ссылка обычным файлом: $_dst"
        return 0
      fi
      rm -f "$_tmp" 2>/dev/null || true
    fi
    echo "  ВНИМАНИЕ: нет файла в комплекте: $_src"
    return 0
  fi
  if [ -L "$_dst" ]; then
    _tmp="${_dst}.tmp.$$"
    if [ -r "$_dst" ] && [ -s "$_dst" ]; then
      cp -L "$_dst" "$_tmp" 2>/dev/null || cp "$_src" "$_tmp"
    else
      cp "$_src" "$_tmp"
    fi
    chmod "$_mode" "$_tmp" 2>/dev/null || true
    mv -f "$_tmp" "$_dst"
    chmod "$_mode" "$_dst" 2>/dev/null || true
    echo "  заменена ссылка обычным файлом: $_dst"
  elif [ -e "$_dst" ]; then
    chmod "$_mode" "$_dst" 2>/dev/null || true
    echo "  уже есть: $_dst"
  else
    cp "$_src" "$_dst"
    chmod "$_mode" "$_dst" 2>/dev/null || true
    echo "  скопировано: $_dst"
  fi
}

# Сток аккаунтов и auth.json — обычные файлы (не симлинки) с правами 600.
POOL_FILE="$MULTI_AUTH_DIR/openai-codex-accounts.json"
install_secret_if_absent "$SELF_DIR/seed/multi-auth/openai-codex-accounts.json" "$POOL_FILE" 600
if [ ! -e "$POOL_FILE" ]; then
  _tmp_pool="${POOL_FILE}.tmp.$$"
  "$NODE_BIN" -e 'const fs=require("fs");const s={version:1,affinityGeneration:0,activeIndex:0,activeIndexByFamily:{},accounts:[]};fs.writeFileSync(process.argv[1],JSON.stringify(s,null,2)+"\n",{mode:0o600});' "$_tmp_pool"
  chmod 600 "$_tmp_pool"
  mv -f "$_tmp_pool" "$POOL_FILE"
  echo "  создан пустой пул — добавьте аккаунты в окне: $POOL_FILE"
fi
install_secret_if_absent "$SELF_DIR/seed/auth.json" "$CODEX_DIR/auth.json" 600
if [ ! -f "$CODEX_DIR/auth.json" ] && [ ! -f "$SELF_DIR/seed/auth.json" ]; then
  echo "  ~/.codex/auth.json пока нет — вход выполнится после добавления аккаунта (auth-sync создаст его сам)"
fi

# Конфиг путей/прокси для systemd-службы роутера — только если ещё нет.
if [ ! -e "$ENV_FILE" ]; then
  cat > "$ENV_FILE" <<EOF
CODEX_MULTI_AUTH_DIR="$MULTI_AUTH_DIR"
CODEX_MULTI_AUTH_APP_BIND_DIR="$APP_BIND_DIR"
HTTPS_PROXY="http://127.0.0.1:$RELAY_PORT"
HTTP_PROXY="http://127.0.0.1:$RELAY_PORT"
NO_PROXY="localhost,127.0.0.1,::1"
no_proxy="localhost,127.0.0.1,::1"
NODE_USE_ENV_PROXY="1"
CODEX_MULTI_AUTH_MODEL_CAPACITY_RETRY_MS=1800000
EOF
  chmod 600 "$ENV_FILE"
  echo "  создан $ENV_FILE"
else
  echo "  уже есть: $ENV_FILE"
fi
chmod 600 "$ENV_FILE" 2>/dev/null || true

# Bind-state роутера (state/status/log в ~/.local/state/codex-multi-auth/app-bind).
BIND_STATE="$APP_BIND_DIR/runtime-rotation-app-bind.json"
BIND_SEED="$SELF_DIR/seed/multi-auth/app-bind/runtime-rotation-app-bind.json"
BIND_FRESH=0
write_new_bind_state() {
  _bind_out="$1"
  "$NODE_BIN" - "$_bind_out" "$NODE_BIN" "$ROUTER_SCRIPT" "$HOME_DIR" "$APP_BIND_DIR" <<'NODE'
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const [p, nodePath, routerScriptPath, home, appBindDir] = process.argv.slice(2);
const s = {
  nativeOpenai: true,
  version: 1,
  platform: "linux",
  host: "127.0.0.1",
  port: 45857,
  baseUrl: "http://127.0.0.1:45857",
  configPath: path.join(home, ".codex", "config.toml"),
  statePath: p,
  backupPath: path.join(appBindDir, "codex-config-backup.json"),
  statusPath: path.join(appBindDir, "runtime-rotation-app-bind-status.json"),
  logPath: path.join(appBindDir, "runtime-rotation-app-router.log"),
  nodePath: nodePath,
  routerScriptPath: routerScriptPath,
  startupPath: null,
  launchAgentPath: null,
  clientApiKey: crypto.randomBytes(16).toString("hex"),
  identityToken: crypto.randomBytes(24).toString("hex"),
};
fs.writeFileSync(p, JSON.stringify(s, null, 2) + "\n", { mode: 0o600 });
try { fs.chmodSync(p, 0o600); } catch (e) {}
NODE
}
if [ ! -e "$BIND_STATE" ] && [ ! -L "$BIND_STATE" ]; then
  if [ -f "$BIND_SEED" ]; then
    cp "$BIND_SEED" "$BIND_STATE"
    echo "  скопировано: $BIND_STATE"
  else
    write_new_bind_state "$BIND_STATE"
    echo "  создан новый bind-state: $BIND_STATE"
  fi
  BIND_FRESH=1
elif [ -L "$BIND_STATE" ]; then
  _tmp_bind="${BIND_STATE}.tmp.$$"
  if [ -r "$BIND_STATE" ] && [ -s "$BIND_STATE" ]; then
    if ! cp -L "$BIND_STATE" "$_tmp_bind" 2>/dev/null; then
      if [ -f "$BIND_SEED" ]; then
        cp "$BIND_SEED" "$_tmp_bind"
      else
        write_new_bind_state "$_tmp_bind"
      fi
    fi
  elif [ -f "$BIND_SEED" ]; then
    cp "$BIND_SEED" "$_tmp_bind"
  else
    write_new_bind_state "$_tmp_bind"
  fi
  chmod 600 "$_tmp_bind"
  mv -f "$_tmp_bind" "$BIND_STATE"
  echo "  заменена ссылка обычным файлом: $BIND_STATE"
else
  echo "  уже есть: $BIND_STATE"
fi
chmod 600 "$BIND_STATE"

# Пути/порт/платформа в bind-state — под Linux и порт 45857.
# Срабатывает и для свежего файла (из комплекта), и для существующего со старыми
# Windows-путями/портом 7481; identityToken/clientApiKey сохраняются, старый файл — в backup.
BIND_FIX_RESULT="$("$NODE_BIN" -e '
const fs = require("fs");
const path = require("path");
const p = process.argv[1];
const nodePath = process.argv[2];
const routerScriptPath = process.argv[3];
const fresh = process.argv[4] === "1";
const home = process.argv[5];
const appBindDir = process.argv[6];
let raw;
try { raw = fs.readFileSync(p, "utf8").replace(/^\uFEFF/, ""); } catch (e) { process.exit(0); }
let s;
try { s = JSON.parse(raw); } catch (e) { console.error("bind-state не JSON: " + p); process.exit(0); }
if (!s || typeof s !== "object" || Array.isArray(s)) { process.exit(0); }
const want = {
  platform: "linux",
  host: "127.0.0.1",
  port: 45857,
  baseUrl: "http://127.0.0.1:45857",
  configPath: home + "/.codex/config.toml",
  statePath: p,
  backupPath: path.join(appBindDir, "codex-config-backup.json"),
  statusPath: path.join(appBindDir, "runtime-rotation-app-bind-status.json"),
  logPath: path.join(appBindDir, "runtime-rotation-app-router.log"),
  nodePath: nodePath,
  routerScriptPath: routerScriptPath,
  startupPath: null,
  launchAgentPath: null,
};
let bad = false;
for (const k of Object.keys(want)) {
  if (s[k] !== want[k]) { bad = true; break; }
}
if (!bad) { console.log("ok"); process.exit(0); }
let backupMsg = "";
if (!fresh) {
  const stamp = new Date().toISOString().replace(/[^0-9]/g, "").slice(0, 14);
  const bak = p + ".bak-before-linux-" + stamp;
  try {
    fs.copyFileSync(p, bak);
    fs.chmodSync(bak, 0o600);
    backupMsg = " (старый сохранён: " + path.basename(bak) + ")";
  } catch (e) {}
}
if (s.nativeOpenai === undefined) s.nativeOpenai = true;
if (!s.version) s.version = 1;
Object.assign(s, want);
fs.writeFileSync(p, JSON.stringify(s, null, 2) + "\n", { mode: 0o600 });
try { fs.chmodSync(p, 0o600); } catch (e) {}
console.log("fixed" + backupMsg);
' "$BIND_STATE" "$NODE_BIN" "$ROUTER_SCRIPT" "$BIND_FRESH" "$HOME_DIR" "$APP_BIND_DIR" 2>/dev/null || true)"
case "$BIND_FIX_RESULT" in
  fixed*) echo "  bind-state обновлён под Linux/порт $ROUTER_PORT${BIND_FIX_RESULT#fixed}" ;;
  ok) echo "  bind-state уже в порядке" ;;
esac
chmod 600 "$BIND_STATE"

# Скрипты программ — всегда обновляем из комплекта (700).
for f in auto-login.py totp.py sms_service.py fivesim_api.py \
         codex-watchdog.mjs banner-watchdog.mjs proxy-relay.py \
         health-check.py version-switch.py cleanup.py monitor-notify.py \
         backup.py diagnostics.py auth-sync.py apply-per-account-proxy-patch.py; do
  if [ -f "$SELF_DIR/scripts/$f" ]; then
    install -m 700 "$SELF_DIR/scripts/$f" "$ACCOUNTS_DIR/$f"
  else
    echo "  ВНИМАНИЕ: нет скрипта в комплекте: $f"
  fi
done
echo "  скрипты обновлены в $ACCOUNTS_DIR"

# Патч codex-multi-auth: каждый аккаунт ходит через свой прокси (идемпотентно).
if [ "$HAVE_PYTHON" = "1" ] && [ -f "$ACCOUNTS_DIR/apply-per-account-proxy-patch.py" ]; then
  PATCH_TARGET=""
  for _cand in \
    "$NPM_ROOT/codex-multi-auth/dist/lib/request/proxy-fetch.js" \
    "$(dirname "$ROUTER_SCRIPT")/dist/lib/request/proxy-fetch.js" \
    "$HOME_DIR/.local/node/lib/node_modules/codex-multi-auth/dist/lib/request/proxy-fetch.js" \
    "$HOME_DIR/.local/npm/lib/node_modules/codex-multi-auth/dist/lib/request/proxy-fetch.js"; do
    if [ -f "$_cand" ]; then PATCH_TARGET="$_cand"; break; fi
  done
  if [ -n "$PATCH_TARGET" ]; then
    "$PYTHON_BIN" "$ACCOUNTS_DIR/apply-per-account-proxy-patch.py" "$PATCH_TARGET" \
      || echo "  ВНИМАНИЕ: не удалось применить патч прокси (per-account); будет использоваться общий прокси"
  else
    echo "  ВНИМАНИЕ: не найден proxy-fetch.js codex-multi-auth — патч прокси не применён"
  fi
fi

# Конфиги/секреты аккаунтов — только если ещё нет, права 600.
for f in accounts.txt proxy.json proxies.json 5sim.json gmail.json; do
  install_secret_if_absent "$SELF_DIR/seed/codex-accounts/$f" "$ACCOUNTS_DIR/$f" 600
done
if [ ! -e "$ACCOUNTS_DIR/accounts.txt" ]; then
  printf '# email | password | TOTP-секрет [| телефон]\n' > "$ACCOUNTS_DIR/accounts.txt"
  chmod 600 "$ACCOUNTS_DIR/accounts.txt"
  echo "  создан пустой $ACCOUNTS_DIR/accounts.txt"
fi
if [ ! -e "$ACCOUNTS_DIR/proxy.json" ]; then
  cat > "$ACCOUNTS_DIR/proxy.json" <<'EOF'
{
    "server": "http://HOST:PORT",
    "username": "USER",
    "password": "PASS"
}
EOF
  chmod 600 "$ACCOUNTS_DIR/proxy.json"
  echo "  ВНИМАНИЕ: создан шаблон $ACCOUNTS_DIR/proxy.json — впишите свой прокси (server, username, password)"
fi

# config.toml — только если ещё нет (существующий не трогаем по содержимому).
if [ ! -e "$CODEX_DIR/config.toml" ]; then
  cat > "$CODEX_DIR/config.toml" <<'TOML'
# codex-multi-auth native provider begin
model_provider = "openai"
openai_base_url = "http://127.0.0.1:45857"
experimental_realtime_ws_base_url = "http://127.0.0.1:45857"
# codex-multi-auth native provider end
model = "gpt-6.3-astra"
model_reasoning_effort = "low"
service_tier = "priority"
TOML
  chmod 600 "$CODEX_DIR/config.toml"
  echo "  создан ~/.codex/config.toml (указывает на роутер $ROUTER_PORT)"
else
  chmod 600 "$CODEX_DIR/config.toml" 2>/dev/null || true
  echo "  ~/.codex/config.toml уже есть — не трогаю"
fi

# ---- 4. Запускатор приложения (chatgpt) и выбор версии ----
say "Запускатор приложения"
if [ ! -e "$VERSION_FILE" ]; then
  printf 'old\n' > "$VERSION_FILE"
  echo "  создан $VERSION_FILE (old)"
else
  echo "  уже есть: $VERSION_FILE"
fi
chmod 600 "$VERSION_FILE" 2>/dev/null || true

WRITE_WRAPPER=1
if [ -e "$WRAPPER" ]; then
  if grep -qF 'codex-app-version' "$WRAPPER" 2>/dev/null; then
    WRITE_WRAPPER=0
    echo "  обёртка chatgpt уже есть (с выбором версии) — не трогаю"
  elif grep -qF '127.0.0.1:17890' "$WRAPPER" 2>/dev/null; then
    WRITE_WRAPPER=1
  else
    WRITE_WRAPPER=0
    echo "  обёртка chatgpt уже есть (пользовательская) — не трогаю"
  fi
fi
if [ "$WRITE_WRAPPER" = "1" ]; then
  if [ -e "$WRAPPER" ]; then
    cp "$WRAPPER" "$WRAPPER.bak.$(date +%Y%m%d-%H%M%S)" 2>/dev/null || true
  fi
  cat > "$WRAPPER" <<'WRAPPER_EOF'
#!/bin/sh
# Обёртка запуска ChatGPT-приложения через локальный релей прокси.
#
# Локальный релей 127.0.0.1:17890 (codex-proxy-relay.service) сам подставляет
# логин/пароль прокси из proxy.json. Приложение и его дочерний codex-app-server
# общаются с релеем; Chromium/webview получает прокси через --proxy-server.
#
# Версия приложения Codex выбирается файлом состояния (см. version-switch.py):
#   old = рабочая 26.1209.41427 (bundled codex 0.177.4)
#   new = установленная из пакета 26.1212.32238
PROXY="http://127.0.0.1:17890"
OLD_REAL="$HOME/.local/opt/chatgpt-26.1209.41427/usr/lib/chatgpt/ChatGPT"
NEW_REAL="/usr/lib/chatgpt/ChatGPT"
VERSION_FILE="$HOME/.config/codex-accounts/codex-app-version"
if [ -f "$VERSION_FILE" ] && [ "$(cat "$VERSION_FILE" 2>/dev/null)" = "new" ]; then
  REAL="$NEW_REAL"
else
  REAL="$OLD_REAL"
fi
[ -x "$REAL" ] || REAL="$NEW_REAL"

export PATH="$HOME/.local/bin:$PATH"
export HTTPS_PROXY="$PROXY"
export HTTP_PROXY="$PROXY"
export NO_PROXY="localhost,127.0.0.1,::1"
export no_proxy="localhost,127.0.0.1,::1"
# Node-слой приложения (websocket к codex-cloud-backend.chatgpt.com и часть
# fetch-запросов) читает прокси из окружения только с этим флагом.
export NODE_USE_ENV_PROXY=1

mkdir -p "$HOME/.codex" 2>/dev/null || true
echo "$(date -Is) launch proxy=local-relay real=$REAL" >> "$HOME/.codex/chatgpt-wrapper.log" 2>/dev/null || true

exec "$REAL" --proxy-server="$PROXY" --remote-debugging-port=9222 --remote-debugging-address=127.0.0.1 "$@"
WRAPPER_EOF
  chmod 700 "$WRAPPER"
  echo "  создана обёртка: $WRAPPER"
else
  chmod 700 "$WRAPPER" 2>/dev/null || true
fi

# Ярлык приложения в меню и на рабочем столе — запускает через обёртку (прокси-релей).
APPS_DIR="$HOME_DIR/.local/share/applications"
mkdir -p "$APPS_DIR"
cat > "$APPS_DIR/chatgpt.desktop" <<DESKTOP_EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=ChatGPT
Comment=ChatGPT/Codex через локальный прокси-релей
Exec=$WRAPPER %U
Icon=chatgpt
Terminal=false
StartupNotify=true
Categories=Utility;Development;
MimeType=x-scheme-handler/codex;x-scheme-handler/http;x-scheme-handler/https;
DESKTOP_EOF
chmod 644 "$APPS_DIR/chatgpt.desktop" 2>/dev/null || true
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$APPS_DIR" >/dev/null 2>&1 || true
fi
for _desk in "$HOME_DIR/Рабочий стол" "$HOME_DIR/Desktop"; do
  if [ -d "$_desk" ]; then
    cat > "$_desk/ChatGPT.desktop" <<DESKTOP_EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=ChatGPT
Exec=$WRAPPER %U
Icon=chatgpt
Terminal=false
StartupNotify=true
Categories=Utility;Development;
DESKTOP_EOF
    chmod 755 "$_desk/ChatGPT.desktop" 2>/dev/null || true
    if command -v gio >/dev/null 2>&1; then
      gio set "$_desk/ChatGPT.desktop" metadata::trusted true >/dev/null 2>&1 || true
    fi
  fi
done
echo "  ярлык ChatGPT: $APPS_DIR/chatgpt.desktop"

# GUI-бинарник: мягко остановить запущенный GUI, обновить файл и перезапустить.
GUI_WAS_RUNNING=0
GUI_PGREP_PATTERN="codex-accounts-gui($| )"
if [ "$ACCOUNTS_DIR" != "$HOME_DIR/Documents/project/codex-accounts" ]; then
  GUI_PGREP_PATTERN="$GUI_PATH"
fi
if command -v pgrep >/dev/null 2>&1 && pgrep -f -- "$GUI_PGREP_PATTERN" >/dev/null 2>&1; then
  GUI_WAS_RUNNING=1
  echo "  GUI запущен — мягко останавливаю перед обновлением"
  if command -v pkill >/dev/null 2>&1; then
    pkill -TERM -f -- "$GUI_PGREP_PATTERN" 2>/dev/null || true
  fi
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30; do
    pgrep -f -- "$GUI_PGREP_PATTERN" >/dev/null 2>&1 || break
    sleep 0.1
  done
  if command -v pkill >/dev/null 2>&1 && pgrep -f -- "$GUI_PGREP_PATTERN" >/dev/null 2>&1; then
    pkill -KILL -f -- "$GUI_PGREP_PATTERN" 2>/dev/null || true
    sleep 0.3
  fi
fi
if [ -f "$SELF_DIR/bin/codex-accounts-gui" ]; then
  install -m 755 "$SELF_DIR/bin/codex-accounts-gui" "$GUI_PATH"
  echo "  GUI: $GUI_PATH"
else
  echo "  ВНИМАНИЕ: не найден $SELF_DIR/bin/codex-accounts-gui"
fi
if [ "$GUI_WAS_RUNNING" = "1" ] && [ -x "$GUI_PATH" ]; then
  if command -v setsid >/dev/null 2>&1; then
    setsid env HOME="$HOME_DIR" DISPLAY="$DISPLAY_VALUE" XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" \
      DBUS_SESSION_BUS_ADDRESS="$DBUS_ADDR" PATH="$PATH_FOR_DESKTOP" \
      CODEX_ACCOUNTS_DIR="$ACCOUNTS_DIR" "$GUI_PATH" >/dev/null 2>&1 < /dev/null &
  else
    nohup env HOME="$HOME_DIR" DISPLAY="$DISPLAY_VALUE" XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" \
      DBUS_SESSION_BUS_ADDRESS="$DBUS_ADDR" PATH="$PATH_FOR_DESKTOP" \
      CODEX_ACCOUNTS_DIR="$ACCOUNTS_DIR" "$GUI_PATH" >/dev/null 2>&1 < /dev/null &
  fi
  disown 2>/dev/null || true
  echo "  GUI перезапущен в фоне"
fi

# Логи/out, если уже есть, — только для владельца.
for f in "$ACCOUNTS_DIR"/*.log "$ACCOUNTS_DIR"/*.log.err "$ACCOUNTS_DIR"/*.out \
         "$ACCOUNTS_DIR"/login-*.out.txt "$CODEX_DIR"/chatgpt-wrapper.log "$APP_BIND_DIR"/*; do
  if [ -f "$f" ]; then
    chmod 600 "$f" 2>/dev/null || true
  fi
done

# identityToken для юнита роутера: из bind-state или существующего env/state/юнита.
SYSTEMD_DIR="$HOME_DIR/.config/systemd/user"
mkdir -p "$SYSTEMD_DIR"
chmod 700 "$SYSTEMD_DIR" 2>/dev/null || true
ROUTER_UNIT="$SYSTEMD_DIR/codex-multi-auth-router.service"
IDENTITY_TOKEN="$("$NODE_BIN" -e '
const fs = require("fs");
let tok = "";
for (const f of process.argv.slice(1)) {
  if (!f) continue;
  let txt = "";
  try { txt = fs.readFileSync(f, "utf8"); } catch (e) { continue; }
  const trimmed = txt.trim();
  if (!trimmed) continue;
  if (trimmed.startsWith("{")) {
    try {
      const d = JSON.parse(trimmed);
      if (d && typeof d.identityToken === "string" && d.identityToken.trim()) {
        tok = d.identityToken.trim();
        break;
      }
    } catch (e) {}
  }
  const patterns = [
    /(?:^|\n)\s*(?:export\s+)?[A-Za-z0-9_]*[Ii]dentity[Tt]oken\s*=\s*"?([^"\r\n]+)"?/,
    /--identity-token(?:\s+|=)"?([^"\s]+)"?/,
  ];
  for (const re of patterns) {
    const m = trimmed.match(re);
    if (m && m[1] && m[1].trim()) { tok = m[1].trim(); break; }
  }
  if (tok) break;
}
console.log(tok);
' "$BIND_STATE" "$MULTI_AUTH_DIR/app-bind/runtime-rotation-app-bind.json" \
  "$ENV_FILE" "$ROUTER_UNIT" "$SELF_DIR/seed/multi-auth/app-bind/runtime-rotation-app-bind.json" 2>/dev/null || true)"

# ---- 5. Службы systemd (user) ----
say "Службы"
TEST_BIN="/usr/bin/test"
[ -x "$TEST_BIN" ] || TEST_BIN="/bin/test"

# Роутер пула (порт 45857). Существующий рабочий юнит не перезаписываем.
ROUTER_UNIT_CHANGED=0
if [ -f "$ROUTER_UNIT" ] && grep -q 'codex-app-router\.js' "$ROUTER_UNIT" 2>/dev/null \
   && grep -q "$ROUTER_PORT" "$ROUTER_UNIT" 2>/dev/null \
   && grep -q 'app-bind' "$ROUTER_UNIT" 2>/dev/null; then
  echo "  существующий юнит роутера оставлен как есть: $ROUTER_UNIT"
else
  if [ -f "$ROUTER_UNIT" ]; then
    cp "$ROUTER_UNIT" "$ROUTER_UNIT.bak.$(date +%Y%m%d-%H%M%S)" 2>/dev/null || true
  fi
  IDENTITY_PART=""
  if [ -n "$IDENTITY_TOKEN" ]; then
    IDENTITY_PART=" --identity-token \"$IDENTITY_TOKEN\""
  fi
  cat > "$ROUTER_UNIT" <<EOF
[Unit]
Description=codex-multi-auth runtime router for the Codex app
After=network-online.target

[Service]
EnvironmentFile=%h/.config/codex-multi-auth/env
ExecStartPre=$TEST_BIN -f "$MULTI_AUTH_DIR/openai-codex-accounts.json"
ExecStart="$NODE_BIN" "$ROUTER_SCRIPT" --port $ROUTER_PORT --status "$APP_BIND_DIR/runtime-rotation-app-bind-status.json"$IDENTITY_PART --state "$APP_BIND_DIR/runtime-rotation-app-bind.json" --log "$APP_BIND_DIR/runtime-rotation-app-router.log" --max-log-bytes 1048576
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF
  ROUTER_UNIT_CHANGED=1
  echo "  создан юнит роутера: $ROUTER_UNIT (порт $ROUTER_PORT)"
fi
chmod 600 "$ROUTER_UNIT" 2>/dev/null || true

# Локальный релей прокси (127.0.0.1:17890).
HAVE_RELAY=0
if [ "$HAVE_PYTHON" = "1" ] && [ -f "$ACCOUNTS_DIR/proxy-relay.py" ]; then
  cat > "$SYSTEMD_DIR/codex-proxy-relay.service" <<EOF
[Unit]
Description=Local CONNECT relay to the configured upstream proxy (for Codex app/webview)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$ACCOUNTS_DIR
ExecStart="$PYTHON_BIN" "$ACCOUNTS_DIR/proxy-relay.py"
Restart=always
RestartSec=3
Environment="HOME=$HOME_DIR"
Environment="CODEX_ACCOUNTS_DIR=$ACCOUNTS_DIR"
Environment="PATH=$PATH_FOR_DESKTOP"

[Install]
WantedBy=default.target
EOF
  chmod 600 "$SYSTEMD_DIR/codex-proxy-relay.service"
  HAVE_RELAY=1
  echo "  сервис: $SYSTEMD_DIR/codex-proxy-relay.service"
else
  echo "  ВНИМАНИЕ: proxy-relay.py или python3 не найдены — релей не установлен"
fi

# Баннер-вотчдог для десктоп-приложения ChatGPT (CDP-порт 9222).
HAVE_BANNER=0
if [ -f "$ACCOUNTS_DIR/banner-watchdog.mjs" ]; then
  cat > "$SYSTEMD_DIR/banner-watchdog.service" <<EOF
[Unit]
Description=Codex banner watchdog (auto-fix stale quota banner via CDP)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$ACCOUNTS_DIR
ExecStart="$NODE_BIN" "$ACCOUNTS_DIR/banner-watchdog.mjs"
Restart=always
RestartSec=10
Environment="HOME=$HOME_DIR"
Environment="DISPLAY=$DISPLAY_VALUE"
Environment="DBUS_SESSION_BUS_ADDRESS=$DBUS_ADDR"
Environment="PATH=$PATH_FOR_DESKTOP"

[Install]
WantedBy=default.target
EOF
  chmod 600 "$SYSTEMD_DIR/banner-watchdog.service"
  HAVE_BANNER=1
  echo "  сервис: $SYSTEMD_DIR/banner-watchdog.service"
fi

# Монитор с desktop-уведомлениями о проблемах.
HAVE_MONITOR=0
if [ "$HAVE_PYTHON" = "1" ] && [ -f "$ACCOUNTS_DIR/monitor-notify.py" ]; then
  cat > "$SYSTEMD_DIR/codex-monitor.service" <<EOF
[Unit]
Description=Codex Accounts monitor (desktop notifications about limits/proxy/services)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$ACCOUNTS_DIR
ExecStart="$PYTHON_BIN" "$ACCOUNTS_DIR/monitor-notify.py"
Restart=always
RestartSec=10
Environment="HOME=$HOME_DIR"
Environment="DISPLAY=$DISPLAY_VALUE"
Environment="DBUS_SESSION_BUS_ADDRESS=$DBUS_ADDR"
Environment="XDG_RUNTIME_DIR=$XDG_RUNTIME_DIR"
Environment="PATH=$PATH_FOR_DESKTOP"

[Install]
WantedBy=default.target
EOF
  chmod 600 "$SYSTEMD_DIR/codex-monitor.service"
  HAVE_MONITOR=1
  echo "  сервис: $SYSTEMD_DIR/codex-monitor.service"
fi

# Синхронизация auth.json с пулом аккаунтов.
HAVE_AUTH_SYNC=0
if [ "$HAVE_PYTHON" = "1" ] && [ -f "$ACCOUNTS_DIR/auth-sync.py" ]; then
  cat > "$SYSTEMD_DIR/codex-auth-sync.service" <<EOF
[Unit]
Description=Codex Accounts auth sync (keeps auth.json in sync with the account pool)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$ACCOUNTS_DIR
ExecStart="$PYTHON_BIN" "$ACCOUNTS_DIR/auth-sync.py" --loop
Restart=always
RestartSec=5
Environment="HOME=$HOME_DIR"
Environment="DISPLAY=$DISPLAY_VALUE"
Environment="DBUS_SESSION_BUS_ADDRESS=$DBUS_ADDR"
Environment="XDG_RUNTIME_DIR=$XDG_RUNTIME_DIR"
Environment="PATH=$PATH_FOR_DESKTOP"
Environment="CODEX_MULTI_AUTH_DIR=$MULTI_AUTH_DIR"

[Install]
WantedBy=default.target
EOF
  chmod 600 "$SYSTEMD_DIR/codex-auth-sync.service"
  HAVE_AUTH_SYNC=1
  echo "  сервис: $SYSTEMD_DIR/codex-auth-sync.service"
else
  echo "  ВНИМАНИЕ: auth-sync.py или python3 не найдены — синхронизация auth.json не установлена"
fi

# Автозапуск GUI при входе.
AUTOSTART_DIR="$HOME_DIR/.config/autostart"
mkdir -p "$AUTOSTART_DIR"
cat > "$AUTOSTART_DIR/codex-accounts-gui.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Codex Accounts
Comment=Менеджер аккаунтов Codex
Exec=env "PATH=$PATH_FOR_DESKTOP" "CODEX_ACCOUNTS_DIR=$ACCOUNTS_DIR" "$GUI_PATH"
Terminal=false
X-GNOME-Autostart-enabled=true
EOF
echo "  автозапуск GUI: $AUTOSTART_DIR/codex-accounts-gui.desktop"

# Включаем службы; старый codex-watchdog (порт 7481) отключаем.
if command -v systemctl >/dev/null 2>&1; then
  # Старый сторож на 7481 не должен работать и поднимать второй роутер.
  systemctl --user disable --now codex-watchdog.service >/dev/null 2>&1 || true

  if ! systemctl --user daemon-reload 2>/dev/null; then
    echo "  ВНИМАНИЕ: systemctl --user daemon-reload не сработал — службы могут не запуститься"
  fi

  enable_and_restart() {
    _unit="$1"
    systemctl --user enable "$_unit" >/dev/null 2>&1 || true
    if systemctl --user is-active --quiet "$_unit" 2>/dev/null; then
      systemctl --user restart "$_unit" >/dev/null 2>&1 || true
    else
      systemctl --user start "$_unit" >/dev/null 2>&1 || true
    fi
  }

  if [ "$ROUTER_UNIT_CHANGED" = "1" ]; then
    enable_and_restart codex-multi-auth-router.service
  else
    systemctl --user enable codex-multi-auth-router.service >/dev/null 2>&1 || true
    if ! systemctl --user is-active --quiet codex-multi-auth-router.service 2>/dev/null; then
      systemctl --user start codex-multi-auth-router.service >/dev/null 2>&1 || true
    fi
  fi

  if [ "$HAVE_RELAY" = "1" ]; then
    enable_and_restart codex-proxy-relay.service
  fi
  if [ "$HAVE_BANNER" = "1" ]; then
    enable_and_restart banner-watchdog.service
  fi
  if [ "$HAVE_MONITOR" = "1" ]; then
    enable_and_restart codex-monitor.service
  fi
  if [ "$HAVE_AUTH_SYNC" = "1" ]; then
    enable_and_restart codex-auth-sync.service
  fi

  if command -v loginctl >/dev/null 2>&1; then
    loginctl enable-linger "$USER_DIR_NAME" 2>/dev/null || true
  fi

  report_unit() {
    _u="$1"
    _state="$(systemctl --user is-active "$_u" 2>/dev/null || true)"
    printf '  %-34s %s\n' "$_u" "${_state:-unknown}"
  }
  report_unit codex-multi-auth-router.service
  if [ "$HAVE_RELAY" = "1" ]; then report_unit codex-proxy-relay.service; fi
  if [ "$HAVE_BANNER" = "1" ]; then report_unit banner-watchdog.service; fi
  if [ "$HAVE_MONITOR" = "1" ]; then report_unit codex-monitor.service; fi
  if [ "$HAVE_AUTH_SYNC" = "1" ]; then report_unit codex-auth-sync.service; fi
  echo "  codex-watchdog.service (старый, порт 7481): отключён"
else
  echo "  ВНИМАНИЕ: systemd не обнаружен — службы не включены"
fi

# ---- 6. Python (нужен для входов новых аккаунтов, релея и монитора) ----
if [ "$HAVE_PYTHON" != "1" ]; then
  echo ""
  echo "ВНИМАНИЕ: python3 не найден — часть служб и вход новых аккаунтов недоступны."
  echo "Попросите установить пакет python3 (например через менеджер приложений Ubuntu)."
else
  # Python-зависимости для авто-входа (camoufox + браузер).
  if ! "$PYTHON_BIN" -c 'import camoufox' >/dev/null 2>&1; then
    say "Python-зависимости для авто-входа"
    if ! "$PYTHON_BIN" -m pip --version >/dev/null 2>&1; then
      echo "  pip не найден — скачиваю get-pip.py"
      _get_pip="$(mktemp --suffix=.py /tmp/get-pip-XXXXXX)"
      if command -v curl >/dev/null 2>&1; then
        curl -fsSL https://bootstrap.pypa.io/get-pip.py -o "$_get_pip" || true
      elif command -v wget >/dev/null 2>&1; then
        wget -qO "$_get_pip" https://bootstrap.pypa.io/get-pip.py || true
      fi
      if [ -s "$_get_pip" ]; then
        "$PYTHON_BIN" "$_get_pip" --user --break-system-packages \
          || echo "  ВНИМАНИЕ: не удалось установить pip"
      else
        echo "  ВНИМАНИЕ: не удалось скачать get-pip.py"
      fi
      rm -f "$_get_pip"
    fi
    if "$PYTHON_BIN" -m pip --version >/dev/null 2>&1; then
      echo "  ставлю camoufox[geoip]..."
      "$PYTHON_BIN" -m pip install --user --break-system-packages "camoufox[geoip]" \
        || echo "  ВНИМАНИЕ: не удалось установить camoufox — авто-вход может не работать"
    else
      echo "  ВНИМАНИЕ: pip недоступен — camoufox не установлен"
    fi
  fi
  if "$PYTHON_BIN" -c 'import camoufox' >/dev/null 2>&1; then
    if [ ! -d "$HOME_DIR/.cache/camoucat/browsers" ] && [ ! -d "$HOME_DIR/.cache/camoufox/browsers" ]; then
      echo "  скачиваю браузер camoufox (camoufox fetch, может занять время)..."
      "$PYTHON_BIN" -m camoufox fetch \
        || echo "  ВНИМАНИЕ: не удалось скачать браузер camoufox — авто-вход может не работать"
    fi
  fi
fi

say "Готово"
cat <<EOF
Всё установлено.

  * Роутер пула: порт $ROUTER_PORT, служба codex-multi-auth-router.service.
  * Прокси-релей: 127.0.0.1:$RELAY_PORT, служба codex-proxy-relay.service.
  * Баннер-вотчдог: banner-watchdog.service; уведомления: codex-monitor.service.
  * Синхронизация входа: codex-auth-sync.service.
  * Старый сторож codex-watchdog.service (порт 7481) отключён и не устанавливается.
  * GUI аккаунтов откроется сам при следующем входе в систему.
    Сейчас его можно открыть здесь: $GUI_PATH
  * Приложение Codex запускается через $WRAPPER (релей + порт отладки 9222).
  * Проверка и починка служб/приложения — кнопка «Починить» в окне GUI,
    переключение версии приложения (old/new) — там же.

Если что-то не запустилось — нажмите «Починить» в GUI или перезагрузите компьютер.
EOF
