#!/usr/bin/env bash
# Установка Codex Accounts на macOS (Intel и Apple Silicon, без sudo).
#
# Что делает:
#   1. Проверяет, что система — macOS (Darwin).
#   2. Ставит Node.js >= 22.19 в ~/.local/node (официальный tar.gz с nodejs.org).
#   3. Ставит пакет codex-multi-auth (npm, пользовательский prefix, без sudo).
#   4. Создаёт безопасные папки и пустые/шаблонные файлы (~/.codex, пул, proxy.json).
#   5. Привязывает приложение к роутеру официальной командой
#      `codex-multi-auth rotation bind-app --native`.
#   6. Копирует скрипты в ~/Documents/project/codex-accounts и патчит прокси.
#   7. Ставит пользовательские LaunchAgents в ~/Library/LaunchAgents.
#   8. Ставит Python-зависимости (camoufox) best-effort, если есть python3.
#   9. Ставит лаунчер GUI, если готовое .app/бинарник уже есть.
#
# Запуск: двойной клик по install.command (или bash install.command).
set -euo pipefail

if [ "$(uname -s)" != "Darwin" ]; then
  echo "ОШИБКА: install.command предназначен только для macOS (обнаружено: $(uname -s))." >&2
  echo "Для Ubuntu используйте codex-accounts-ubuntu/install.sh, для Windows — codex-accounts-windows/install.cmd." >&2
  exit 1
fi

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/codex-accounts-install.XXXXXX")"
cleanup() {
  rm -rf "$TMP_DIR" 2>/dev/null || true
}
trap cleanup EXIT

say() { printf '\n=== %s ===\n' "$1"; }

HOME_DIR="$HOME"
UID_NUM="$(id -u)"
CODEX_DIR="$HOME_DIR/.codex"
MULTI_AUTH_DIR="$CODEX_DIR/multi-auth"
STATE_ROOT="$HOME_DIR/.local/state/codex-multi-auth"
APP_BIND_DIR="$STATE_ROOT/app-bind"
ACCOUNTS_STATE_DIR="$HOME_DIR/.local/state/codex-accounts"
ACCOUNTS_DIR="${CODEX_ACCOUNTS_DIR:-$HOME_DIR/Documents/project/codex-accounts}"
case "$ACCOUNTS_DIR" in
  "~/"*) ACCOUNTS_DIR="$HOME_DIR/${ACCOUNTS_DIR#\~/}" ;;
esac
LAUNCH_AGENTS_DIR="$HOME_DIR/Library/LaunchAgents"
LOGS_DIR="$HOME_DIR/Library/Logs/codex-accounts"
NODE_HOME="$HOME_DIR/.local/node"
NPM_USER_PREFIX="$HOME_DIR/.local/npm"
NODE_MAJOR_MIN=22
NODE_MINOR_MIN=19
NODE_DIST_VERSION="v22.24.0"
ROUTER_PORT=45857
RELAY_PORT=17890

export PATH="$HOME_DIR/.local/node/bin:$HOME_DIR/.local/npm/bin:$HOME_DIR/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

# ---- 0. Python (best-effort, нужен для релея, автосинка и авто-входа) ----
PYTHON_BIN=""
HAVE_PYTHON=0
for _py in "$(command -v python3 2>/dev/null || true)" "/opt/homebrew/bin/python3" "/usr/local/bin/python3" "/usr/bin/python3"; do
  if [ -n "$_py" ] && [ -x "$_py" ]; then
    if "$_py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' >/dev/null 2>&1; then
      PYTHON_BIN="$_py"
      HAVE_PYTHON=1
      break
    fi
  fi
done

# ---- 1. Node.js ----
say "Node.js"
version_ok() {
  _bin="$1"
  _raw="$("$_bin" -v 2>/dev/null || true)"
  _ver="${_raw#v}"
  _major="${_ver%%.*}"
  _rest="${_ver#*.}"
  _minor="${_rest%%.*}"
  case "$_major" in ''|*[!0-9]*) return 1 ;; esac
  case "$_minor" in ''|*[!0-9]*) _minor=0 ;; esac
  if [ "$_major" -gt "$NODE_MAJOR_MIN" ]; then
    return 0
  fi
  if [ "$_major" -eq "$NODE_MAJOR_MIN" ] && [ "$_minor" -ge "$NODE_MINOR_MIN" ]; then
    return 0
  fi
  return 1
}

NODE_BIN="$(command -v node 2>/dev/null || true)"
if [ -n "$NODE_BIN" ] && version_ok "$NODE_BIN"; then
  echo "Node.js уже есть: $("$NODE_BIN" -v) ($NODE_BIN)"
else
  ARCH="$(uname -m)"
  case "$ARCH" in
    x86_64) NODE_ARCH="x64" ;;
    arm64|aarch64) NODE_ARCH="arm64" ;;
    *)
      echo "ОШИБКА: неизвестная архитектура '$ARCH'. Поддерживаются Intel (x86_64) и Apple Silicon (arm64)." >&2
      exit 1
      ;;
  esac
  NODE_TGZ_NAME="node-${NODE_DIST_VERSION}-darwin-${NODE_ARCH}.tar.gz"
  NODE_TGZ_URL="https://nodejs.org/dist/${NODE_DIST_VERSION}/${NODE_TGZ_NAME}"
  NODE_SHASUMS_URL="https://nodejs.org/dist/${NODE_DIST_VERSION}/SHASUMS256.txt"
  echo "Node.js >= ${NODE_MAJOR_MIN}.${NODE_MINOR_MIN} не найден — скачиваю ${NODE_DIST_VERSION} (${NODE_ARCH}) в ~/.local/node"
  echo "  $NODE_TGZ_URL"
  NODE_TGZ="$TMP_DIR/node.tar.gz"
  if ! curl -fL --retry 3 --connect-timeout 20 "$NODE_TGZ_URL" -o "$NODE_TGZ"; then
    echo "ОШИБКА: не удалось скачать Node.js с nodejs.org. Проверьте интернет и повторите install.command." >&2
    exit 1
  fi
  NODE_SHASUMS="$TMP_DIR/SHASUMS256.txt"
  if ! curl -fL --retry 3 --connect-timeout 20 "$NODE_SHASUMS_URL" -o "$NODE_SHASUMS"; then
    echo "ОШИБКА: не удалось скачать контрольные суммы Node.js ($NODE_SHASUMS_URL). Проверьте интернет и повторите install.command." >&2
    exit 1
  fi
  NODE_SHA_EXPECTED="$(awk -v f="$NODE_TGZ_NAME" '$2 == f {print $1; exit}' "$NODE_SHASUMS" 2>/dev/null || true)"
  case "$NODE_SHA_EXPECTED" in
    ''|*[!0-9a-fA-F]*)
      echo "ОШИБКА: в SHASUMS256.txt не найдена корректная SHA-256 для $NODE_TGZ_NAME." >&2
      echo "Установка остановлена — проверьте доступ к nodejs.org и повторите install.command." >&2
      exit 1
      ;;
  esac
  if [ "${#NODE_SHA_EXPECTED}" -ne 64 ]; then
    echo "ОШИБКА: неожиданная длина SHA-256 для $NODE_TGZ_NAME в SHASUMS256.txt." >&2
    exit 1
  fi
  if ! command -v shasum >/dev/null 2>&1; then
    echo "ОШИБКА: утилита shasum не найдена — не могу проверить SHA-256 скачанного Node.js." >&2
    exit 1
  fi
  NODE_SHA_EXPECTED="$(printf '%s' "$NODE_SHA_EXPECTED" | tr 'A-F' 'a-f')"
  NODE_SHA_ACTUAL="$(shasum -a 256 "$NODE_TGZ" | awk '{print $1}' | tr 'A-F' 'a-f')"
  if [ "$NODE_SHA_ACTUAL" != "$NODE_SHA_EXPECTED" ]; then
    echo "ОШИБКА: контрольная сумма Node.js не совпала — файл повреждён или подменён." >&2
    echo "  ожидалось: $NODE_SHA_EXPECTED" >&2
    echo "  получено:  $NODE_SHA_ACTUAL" >&2
    echo "Установка остановлена. Повторите install.command." >&2
    exit 1
  fi
  echo "  SHA-256 подтверждена по SHASUMS256.txt"
  mkdir -p "$NODE_HOME"
  tar -xzf "$NODE_TGZ" -C "$NODE_HOME" --strip-components=1
  NODE_BIN="$NODE_HOME/bin/node"
  if [ ! -x "$NODE_BIN" ] || ! version_ok "$NODE_BIN"; then
    echo "ОШИБКА: Node.js распакован, но не запускается: $NODE_BIN" >&2
    exit 1
  fi
  echo "Node.js установлен: $("$NODE_BIN" -v)"
fi

NODE_BIN_DIR="$(dirname "$NODE_BIN")"
export PATH="$NODE_BIN_DIR:$PATH"

# PATH для будущих терминалов/приложений.
PROFILE_NODE='export PATH="$HOME/.local/node/bin:$PATH"'
PROFILE_NPM='export PATH="$HOME/.local/npm/bin:$PATH"'
for _rc in "$HOME_DIR/.zprofile" "$HOME_DIR/.bash_profile"; do
  touch "$_rc" 2>/dev/null || true
  if ! grep -qF "$PROFILE_NODE" "$_rc" 2>/dev/null; then
    printf '\n%s\n' "$PROFILE_NODE" >> "$_rc"
  fi
  if ! grep -qF "$PROFILE_NPM" "$_rc" 2>/dev/null; then
    printf '\n%s\n' "$PROFILE_NPM" >> "$_rc"
  fi
done

NPM_BIN="$NODE_BIN_DIR/npm"
if [ ! -x "$NPM_BIN" ]; then
  NPM_BIN="$(command -v npm 2>/dev/null || true)"
fi
if [ -z "$NPM_BIN" ] || [ ! -x "$NPM_BIN" ]; then
  echo "ОШИБКА: npm не найден рядом с Node.js ($NODE_BIN_DIR). Переустановите Node.js и повторите." >&2
  exit 1
fi

# ---- 2. codex-multi-auth ----
say "Пакет codex-multi-auth"
NPM_PREFIX="$("$NPM_BIN" config get prefix 2>/dev/null || true)"
USE_USER_PREFIX=0
case "$NPM_PREFIX" in
  "$HOME_DIR"/*) [ -w "$NPM_PREFIX" ] || USE_USER_PREFIX=1 ;;
  *) USE_USER_PREFIX=1 ;;
esac
if [ "$USE_USER_PREFIX" = "1" ]; then
  NPM_PREFIX="$NPM_USER_PREFIX"
  mkdir -p "$NPM_PREFIX"
  "$NPM_BIN" config set prefix "$NPM_PREFIX" >/dev/null
  echo "npm перенаправлен в ~/.local/npm (без sudo)"
fi
export PATH="$NPM_PREFIX/bin:$PATH"

find_cli() {
  for _c in \
    "$(command -v codex-multi-auth 2>/dev/null || true)" \
    "$NPM_PREFIX/bin/codex-multi-auth" \
    "$NPM_USER_PREFIX/bin/codex-multi-auth" \
    "$NODE_HOME/bin/codex-multi-auth"; do
    if [ -n "$_c" ] && [ -x "$_c" ]; then
      printf '%s\n' "$_c"
      return 0
    fi
  done
  return 1
}

CLI_BIN="$(find_cli 2>/dev/null || true)"
if [ -z "$CLI_BIN" ]; then
  echo "Устанавливаю codex-multi-auth через npm (может занять пару минут)..."
  NPM_INSTALL_OK=0
  if "$NPM_BIN" install -g codex-multi-auth; then
    NPM_INSTALL_OK=1
  else
    echo "ВНИМАНИЕ: npm install -g codex-multi-auth завершился с ошибкой." >&2
  fi
  hash -r 2>/dev/null || true
  CLI_BIN="$(find_cli 2>/dev/null || true)"
  if [ "$NPM_INSTALL_OK" != "1" ] || [ -z "$CLI_BIN" ]; then
    echo "ОШИБКА: пакет codex-multi-auth не установлен. Проверьте интернет и права на $NPM_PREFIX, затем повторите install.command." >&2
    exit 1
  fi
  echo "Установлен: $("$CLI_BIN" --version 2>/dev/null || echo ok)"
else
  echo "Уже установлен: $("$CLI_BIN" --version 2>/dev/null || echo ok) ($CLI_BIN)"
fi

NPM_ROOT="$("$NPM_BIN" root -g 2>/dev/null || true)"
if [ -z "$NPM_ROOT" ]; then
  NPM_ROOT="$NODE_HOME/lib/node_modules"
fi

PATH_FOR_SERVICES="$NODE_BIN_DIR:$NPM_PREFIX/bin:$HOME_DIR/.local/node/bin:$HOME_DIR/.local/npm/bin:$HOME_DIR/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
PATH_FOR_DESKTOP="$NODE_BIN_DIR:$NPM_PREFIX/bin:$HOME_DIR/.local/node/bin:$HOME_DIR/.local/npm/bin:$HOME_DIR/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

# ---- 3. Папки, данные, конфиги ----
say "Папки и данные"
mkdir -p "$CODEX_DIR" "$MULTI_AUTH_DIR" "$APP_BIND_DIR" "$ACCOUNTS_DIR" \
  "$ACCOUNTS_STATE_DIR" "$HOME_DIR/.local/bin" "$LAUNCH_AGENTS_DIR" "$LOGS_DIR"
chmod 700 "$CODEX_DIR" "$MULTI_AUTH_DIR" "$STATE_ROOT" "$APP_BIND_DIR" \
  "$ACCOUNTS_DIR" "$ACCOUNTS_STATE_DIR" "$LOGS_DIR" 2>/dev/null || true
chmod 600 "$ACCOUNTS_DIR/proxy.json" 2>/dev/null || true

POOL_FILE="$MULTI_AUTH_DIR/openai-codex-accounts.json"
if [ ! -e "$POOL_FILE" ]; then
  cat > "$POOL_FILE" <<'JSON'
{
  "version": 1,
  "affinityGeneration": 0,
  "activeIndex": 0,
  "activeIndexByFamily": {},
  "accounts": []
}
JSON
  chmod 600 "$POOL_FILE"
  echo "  создан пустой пул аккаунтов: $POOL_FILE"
else
  chmod 600 "$POOL_FILE" 2>/dev/null || true
  echo "  пул аккаунтов уже есть: $POOL_FILE"
fi

ACCOUNTS_TXT="$ACCOUNTS_DIR/accounts.txt"
if [ ! -e "$ACCOUNTS_TXT" ]; then
  : > "$ACCOUNTS_TXT"
  chmod 600 "$ACCOUNTS_TXT"
  echo "  создан пустой $ACCOUNTS_TXT"
else
  chmod 600 "$ACCOUNTS_TXT" 2>/dev/null || true
fi

PROXY_JSON="$ACCOUNTS_DIR/proxy.json"
if [ ! -e "$PROXY_JSON" ]; then
  cat > "$PROXY_JSON" <<'JSON'
{
    "server": "http://HOST:PORT",
    "username": "USER",
    "password": "PASS"
}
JSON
  chmod 600 "$PROXY_JSON"
  echo "  ВНИМАНИЕ: создан шаблон $PROXY_JSON — впишите свой прокси (server, username, password)"
else
  chmod 600 "$PROXY_JSON" 2>/dev/null || true
  echo "  proxy.json уже есть: $PROXY_JSON"
fi

CONFIG_TOML="$CODEX_DIR/config.toml"
if [ ! -e "$CONFIG_TOML" ]; then
  cat > "$CONFIG_TOML" <<TOML
# codex-multi-auth native provider begin
model_provider = "openai"
openai_base_url = "http://127.0.0.1:${ROUTER_PORT}"
experimental_realtime_ws_base_url = "http://127.0.0.1:${ROUTER_PORT}"
# codex-multi-auth native provider end
model = "gpt-6.3-astra"
model_reasoning_effort = "low"
service_tier = "priority"
TOML
  chmod 600 "$CONFIG_TOML"
  echo "  создан $CONFIG_TOML (итоговый порт роутера — из bind-state/config.toml после bind-app --native)"
else
  chmod 600 "$CONFIG_TOML" 2>/dev/null || true
  echo "  config.toml уже есть — не трогаю"
fi

# ---- 4. Скрипты ----
say "Скрипты"
if [ -d "$SELF_DIR/scripts" ]; then
  for _f in "$SELF_DIR"/scripts/*; do
    if [ -f "$_f" ]; then
      _base="$(basename "$_f")"
      cp "$_f" "$ACCOUNTS_DIR/$_base"
      chmod 700 "$ACCOUNTS_DIR/$_base"
    fi
  done
  echo "  скрипты обновлены в $ACCOUNTS_DIR"
else
  echo "ОШИБКА: не найдена папка scripts рядом с install.command ($SELF_DIR/scripts)." >&2
  exit 1
fi

# Привязка приложения к роутеру: официальная команда пакета (на macOS сама
# создаёт LaunchAgent роутера и managed launcher app).
say "Привязка приложения (codex-multi-auth rotation bind-app --native)"
export CODEX_MULTI_AUTH_DIR="$MULTI_AUTH_DIR"
export CODEX_MULTI_AUTH_APP_BIND_DIR="$APP_BIND_DIR"
echo "Запускаю: $CLI_BIN rotation bind-app --native"
if ! "$CLI_BIN" rotation bind-app --native; then
  echo "" >&2
  echo "ОШИБКА: установленный codex-multi-auth не выполнил команду 'rotation bind-app --native'." >&2
  echo "Похоже, версия CLI отличается или команда завершилась с ошибкой (см. вывод выше)." >&2
  echo "Обновите пакет: npm install -g codex-multi-auth — и снова запустите install.command." >&2
  exit 1
fi
if [ -f "$APP_BIND_DIR/runtime-rotation-app-bind.json" ]; then
  echo "  bind-state: $APP_BIND_DIR/runtime-rotation-app-bind.json"
elif [ -f "$MULTI_AUTH_DIR/app-bind/runtime-rotation-app-bind.json" ]; then
  echo "  bind-state: $MULTI_AUTH_DIR/app-bind/runtime-rotation-app-bind.json"
else
  echo "  ВНИМАНИЕ: bind-app завершился успешно, но runtime-rotation-app-bind.json не найден в $APP_BIND_DIR."
  echo "  Проверьте, что официальный роутер запущен (порт смотрите в bind-state или ~/.codex/config.toml), или перезапустите install.command."
fi

# Патч codex-multi-auth: каждый аккаунт ходит через свой прокси.
say "Патч прокси на аккаунт"
if [ "$HAVE_PYTHON" = "1" ] && [ -f "$ACCOUNTS_DIR/apply-per-account-proxy-patch.py" ]; then
  PATCH_TARGET=""
  for _cand in \
    "$NPM_ROOT/codex-multi-auth/dist/lib/request/proxy-fetch.js" \
    "$NODE_HOME/lib/node_modules/codex-multi-auth/dist/lib/request/proxy-fetch.js" \
    "$NPM_USER_PREFIX/lib/node_modules/codex-multi-auth/dist/lib/request/proxy-fetch.js" \
    "/opt/homebrew/lib/node_modules/codex-multi-auth/dist/lib/request/proxy-fetch.js" \
    "/usr/local/lib/node_modules/codex-multi-auth/dist/lib/request/proxy-fetch.js"; do
    if [ -f "$_cand" ]; then
      PATCH_TARGET="$_cand"
      break
    fi
  done
  if [ -n "$PATCH_TARGET" ]; then
    if ! "$PYTHON_BIN" "$ACCOUNTS_DIR/apply-per-account-proxy-patch.py" "$PATCH_TARGET"; then
      echo "  ВНИМАНИЕ: не удалось применить патч прокси (per-account) — будет использоваться общий прокси"
    fi
  else
    echo "  ВНИМАНИЕ: не найден proxy-fetch.js codex-multi-auth — патч прокси не применён"
  fi
else
  echo "  ВНИМАНИЕ: python3 недоступен — патч прокси не применён (используется общий прокси)"
fi

# ---- 5. Python-зависимости для авто-входа (best-effort) ----
say "Python-зависимости для авто-входа"
if [ "$HAVE_PYTHON" = "1" ]; then
  echo "  Python: $PYTHON_BIN"
  if ! "$PYTHON_BIN" -c 'import camoufox' >/dev/null 2>&1; then
    if "$PYTHON_BIN" -m pip --version >/dev/null 2>&1; then
      echo "  ставлю camoufox[geoip] (может занять пару минут)..."
      if ! "$PYTHON_BIN" -m pip install --user "camoufox[geoip]"; then
        if ! "$PYTHON_BIN" -m pip install --user --break-system-packages "camoufox[geoip]"; then
          echo "  ВНИМАНИЕ: не удалось установить camoufox — авто-вход может не работать."
        fi
      fi
    else
      echo "  ВНИМАНИЕ: pip недоступен — camoufox не установлен, авто-вход может не работать."
    fi
  fi
  if "$PYTHON_BIN" -c 'import camoufox' >/dev/null 2>&1; then
    if [ ! -d "$HOME_DIR/Library/Caches/camoufox/browsers" ] \
      && [ ! -d "$HOME_DIR/.cache/camoufox/browsers" ] \
      && [ ! -d "$HOME_DIR/.cache/camoucat/browsers" ]; then
      echo "  скачиваю браузер camoufox (camoufox fetch, может занять время)..."
      if ! "$PYTHON_BIN" -m camoufox fetch; then
        echo "  ВНИМАНИЕ: не удалось скачать браузер camoufox — авто-вход может не работать."
      fi
    fi
  else
    echo "  ВНИМАНИЕ: модуль camoufox недоступен — авто-вход новых аккаунтов может не работать."
  fi
else
  echo "  ВНИМАНИЕ: python3 не найден. macOS может предложить установить Command Line Tools —"
  echo "  согласитесь или установите Python 3 с python.org, затем снова запустите install.command."
  echo "  Без python3 релей, автосинк и авто-вход работать не будут."
fi

# ---- 6. GUI: лаунчер, если готовое .app/бинарник уже есть ----
say "Окно аккаунтов (GUI)"
GUI_TARGET=""
HAVE_GUI=0
BUNDLE_SRC=""
for _cand in "$SELF_DIR/bin/Codex Accounts.app" "$SELF_DIR/bin/CodexAccounts.app"; do
  if [ -d "$_cand" ]; then
    BUNDLE_SRC="$_cand"
    break
  fi
done
if [ -n "$BUNDLE_SRC" ]; then
  mkdir -p "$HOME_DIR/Applications"
  rm -rf "$HOME_DIR/Applications/Codex Accounts.app"
  cp -R "$BUNDLE_SRC" "$HOME_DIR/Applications/Codex Accounts.app"
  chmod 700 "$HOME_DIR/Applications/Codex Accounts.app/Contents/MacOS/codex-accounts-gui" 2>/dev/null || true
  xattr -dr com.apple.quarantine "$HOME_DIR/Applications/Codex Accounts.app" 2>/dev/null || true
  echo "  установлено приложение: $HOME_DIR/Applications/Codex Accounts.app"
fi
if [ -f "$SELF_DIR/bin/codex-accounts-gui" ]; then
  cp "$SELF_DIR/bin/codex-accounts-gui" "$ACCOUNTS_DIR/codex-accounts-gui-bin"
  chmod 700 "$ACCOUNTS_DIR/codex-accounts-gui-bin"
  xattr -d com.apple.quarantine "$ACCOUNTS_DIR/codex-accounts-gui-bin" 2>/dev/null || true
  echo "  установлен бинарник: $ACCOUNTS_DIR/codex-accounts-gui-bin"
fi

if [ -x "$HOME_DIR/Applications/Codex Accounts.app/Contents/MacOS/codex-accounts-gui" ]; then
  xattr -dr com.apple.quarantine "$HOME_DIR/Applications/Codex Accounts.app" 2>/dev/null || true
  GUI_TARGET="$HOME_DIR/Applications/Codex Accounts.app/Contents/MacOS/codex-accounts-gui"
elif [ -x "$ACCOUNTS_DIR/codex-accounts-gui-bin" ]; then
  GUI_TARGET="$ACCOUNTS_DIR/codex-accounts-gui-bin"
fi

GUI_LAUNCHER="$ACCOUNTS_DIR/codex-accounts-gui"
if [ -n "$GUI_TARGET" ]; then
  HAVE_GUI=1
  cat > "$GUI_LAUNCHER" <<LAUNCHER_EOF
#!/bin/sh
export CODEX_ACCOUNTS_DIR="$ACCOUNTS_DIR"
export PATH="$PATH_FOR_DESKTOP"
exec "$GUI_TARGET" "\$@"
LAUNCHER_EOF
  chmod 700 "$GUI_LAUNCHER"
  # Удобный двойной клик: ~/Applications/CodexAccounts.app (обёртка с CODEX_ACCOUNTS_DIR).
  WRAPPER_APP="$HOME_DIR/Applications/CodexAccounts.app"
  rm -rf "$WRAPPER_APP"
  mkdir -p "$WRAPPER_APP/Contents/MacOS"
  cat > "$WRAPPER_APP/Contents/Info.plist" <<'PLIST_EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>CodexAccounts</string>
  <key>CFBundleDisplayName</key>
  <string>Codex Accounts</string>
  <key>CFBundleIdentifier</key>
  <string>com.codexaccounts.launcher</string>
  <key>CFBundleExecutable</key>
  <string>CodexAccounts</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0.0</string>
  <key>CFBundleVersion</key>
  <string>1</string>
  <key>LSMinimumSystemVersion</key>
  <string>12.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
</dict>
</plist>
PLIST_EOF
  cat > "$WRAPPER_APP/Contents/MacOS/CodexAccounts" <<WRAPPER_EOF
#!/bin/sh
exec "$GUI_LAUNCHER" "\$@"
WRAPPER_EOF
  chmod 700 "$WRAPPER_APP/Contents/MacOS/CodexAccounts"
  xattr -dr com.apple.quarantine "$WRAPPER_APP" 2>/dev/null || true
  echo "  лаунчер: $GUI_LAUNCHER"
  echo "  приложение-обёртка: $WRAPPER_APP"
else
  echo "  GUI пока не найден."
  echo "  Как получить окно аккаунтов:"
  echo "   1) соберите локально: двойной клик по build_gui.command (нужен установленный Rust/cargo);"
  echo "   2) затем снова запустите install.command для автозапуска окна."
  if [ -e "$LAUNCH_AGENTS_DIR/com.codexaccounts.gui.plist" ]; then
    launchctl bootout "gui/$UID_NUM/com.codexaccounts.gui" >/dev/null 2>&1 || true
    rm -f "$LAUNCH_AGENTS_DIR/com.codexaccounts.gui.plist"
  fi
  rm -f "$GUI_LAUNCHER" 2>/dev/null || true
fi

# ---- 7. LaunchAgents ----
say "LaunchAgents"
render_plist() {
  _src="$1"
  _dst="$2"
  if [ ! -f "$_src" ]; then
    echo "ОШИБКА: не найден шаблон LaunchAgent: $_src" >&2
    exit 1
  fi
  "$NODE_BIN" - "$_src" "$_dst" "$HOME_DIR" "$PYTHON_BIN" "$NODE_BIN" \
    "$ACCOUNTS_DIR" "$MULTI_AUTH_DIR" "$PATH_FOR_SERVICES" <<'NODE_EOF'
const fs = require("fs");
const [src, dst, home, python, node, accounts, multi, servicePath] = process.argv.slice(2);
function esc(value) {
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}
let text = fs.readFileSync(src, "utf8");
const map = {
  "__HOME__": home,
  "__PYTHON__": python || "/usr/bin/python3",
  "__NODE__": node,
  "__ACCOUNTS_DIR__": accounts,
  "__MULTI_AUTH_DIR__": multi,
  "__SERVICE_PATH__": servicePath,
};
for (const [key, value] of Object.entries(map)) {
  text = text.split(key).join(esc(value));
}
fs.writeFileSync(dst, text, { mode: 0o600 });
NODE_EOF
  chmod 600 "$_dst" 2>/dev/null || true
}

for _name in proxy-relay auth-sync; do
  render_plist "$SELF_DIR/launchagents/com.codexaccounts.$_name.plist" \
    "$LAUNCH_AGENTS_DIR/com.codexaccounts.$_name.plist"
done
if [ "$HAVE_GUI" = "1" ]; then
  render_plist "$SELF_DIR/launchagents/com.codexaccounts.gui.plist" \
    "$LAUNCH_AGENTS_DIR/com.codexaccounts.gui.plist"
fi

bootstrap_agent() {
  _label="$1"
  _plist="$2"
  launchctl bootout "gui/$UID_NUM/$_label" >/dev/null 2>&1 || true
  if launchctl bootstrap "gui/$UID_NUM" "$_plist" >/dev/null 2>&1; then
    launchctl enable "gui/$UID_NUM/$_label" >/dev/null 2>&1 || true
    launchctl kickstart -k "gui/$UID_NUM/$_label" >/dev/null 2>&1 || true
  else
    launchctl unload "$_plist" >/dev/null 2>&1 || true
    launchctl load -w "$_plist" >/dev/null 2>&1 || true
  fi
  if launchctl print "gui/$UID_NUM/$_label" >/dev/null 2>&1; then
    echo "  $_label: загружен"
  else
    echo "  $_label: НЕ загружен (проверьте $LOGS_DIR)"
  fi
}

if [ "$HAVE_PYTHON" = "1" ] && [ -f "$ACCOUNTS_DIR/proxy-relay.py" ]; then
  bootstrap_agent "com.codexaccounts.proxy-relay" "$LAUNCH_AGENTS_DIR/com.codexaccounts.proxy-relay.plist"
else
  echo "  com.codexaccounts.proxy-relay: plist создан, но не запущен (нужен python3)"
fi
if [ "$HAVE_PYTHON" = "1" ] && [ -f "$ACCOUNTS_DIR/auth-sync.py" ]; then
  bootstrap_agent "com.codexaccounts.auth-sync" "$LAUNCH_AGENTS_DIR/com.codexaccounts.auth-sync.plist"
else
  echo "  com.codexaccounts.auth-sync: plist создан, но не запущен (нужен python3)"
fi
if [ "$HAVE_GUI" = "1" ]; then
  bootstrap_agent "com.codexaccounts.gui" "$LAUNCH_AGENTS_DIR/com.codexaccounts.gui.plist"
fi

# Права на существующие логи/данные — только владельцу.
for _f in "$LOGS_DIR"/*.log "$ACCOUNTS_STATE_DIR"/*.log "$ACCOUNTS_DIR"/*.log; do
  if [ -f "$_f" ]; then
    chmod 600 "$_f" 2>/dev/null || true
  fi
done

say "Готово"
cat <<EOF
Всё установлено.

  * Node.js: $("$NODE_BIN" -v) ($NODE_BIN)
  * Пакет codex-multi-auth: $CLI_BIN (роутер на loopback-порту из bind-state/config.toml, привязка выполнена)
  * Прокси-релей: 127.0.0.1:$RELAY_PORT (LaunchAgent com.codexaccounts.proxy-relay)
  * Автосинхронизация входа: LaunchAgent com.codexaccounts.auth-sync
  * Скрипты и конфиги: $ACCOUNTS_DIR
  * Впишите свой прокси в: $ACCOUNTS_DIR/proxy.json
  * Пул аккаунтов: $POOL_FILE (пока пуст — добавьте аккаунты в окне кнопкой «+»)
  * LaunchAgents: $LAUNCH_AGENTS_DIR/com.codexaccounts.*.plist
  * Логи: $LOGS_DIR/
EOF
if [ "$HAVE_GUI" = "1" ]; then
  echo "  * Окно аккаунтов: $HOME_DIR/Applications/CodexAccounts.app (лаунчер $GUI_LAUNCHER)"
else
  echo "  * Окно аккаунтов пока не установлено — запустите build_gui.command, затем снова install.command."
fi
cat <<'SUMMARY_EOF'

Проверка и починка: health-check.py --json в папке скриптов (или кнопка «Починить» в окне).
Если что-то не запустилось — перезапустите install.command или компьютер.
SUMMARY_EOF
