#!/usr/bin/env bash
# Локальная сборка окна аккаунтов Codex Accounts на macOS (Intel и Apple Silicon).
#
# Что делает:
#   1. Берёт исходники GUI из папки gui-src рядом с этим скриптом
#      (codex-accounts-macos/gui-src; сеть не нужна).
#   2. Собирает `cargo build --release` (нужен установленный Rust/cargo).
#   3. Собирает минимальный .app с Info.plist и иконкой из gui-src/assets (если есть).
#   4. Устанавливает в ~/Applications/Codex Accounts.app.
#
# Запуск: двойной клик по build_gui.command (или bash build_gui.command).
set -euo pipefail

if [ "$(uname -s)" != "Darwin" ]; then
  echo "ОШИБКА: build_gui.command предназначен только для macOS (обнаружено: $(uname -s))." >&2
  exit 1
fi

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/codex-accounts-gui.XXXXXX")"
cleanup() {
  rm -rf "$TMP_DIR" 2>/dev/null || true
}
trap cleanup EXIT

HOME_DIR="$HOME"
GUI_SRC="$SELF_DIR/gui-src"
APP_DEST="$HOME_DIR/Applications/Codex Accounts.app"

export PATH="$HOME_DIR/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

say() { printf '\n=== %s ===\n' "$1"; }

say "Исходники GUI"
if [ ! -d "$GUI_SRC" ]; then
  echo "ОШИБКА: не найдена папка исходников GUI: $GUI_SRC" >&2
  echo "Она должна лежать рядом с build_gui.command (codex-accounts-macos/gui-src)." >&2
  echo "Скачайте репозиторий Codex Accounts целиком (Code → Download ZIP или git clone) и повторите запуск." >&2
  exit 1
fi
if [ ! -f "$GUI_SRC/Cargo.toml" ]; then
  echo "ОШИБКА: в папке $GUI_SRC нет Cargo.toml — исходники GUI неполные." >&2
  echo "Скачайте репозиторий Codex Accounts заново и повторите запуск." >&2
  exit 1
fi
echo "Использую: $GUI_SRC"

if ! command -v cargo >/dev/null 2>&1; then
  echo "" >&2
  echo "ОШИБКА: Rust/cargo не найден — без него собрать GUI на Mac нельзя." >&2
  echo "Установите Rust с https://rustup.rs (или через Homebrew) и снова запустите build_gui.command." >&2
  exit 1
fi

say "Сборка cargo build --release"
echo "Это может занять несколько минут..."
(
  cd "$GUI_SRC"
  cargo build --release --manifest-path "$GUI_SRC/Cargo.toml"
)

GUI_BIN="$GUI_SRC/target/release/codex-accounts-gui"
if [ ! -x "$GUI_BIN" ]; then
  echo "ОШИБКА: после сборки не найден бинарник $GUI_BIN." >&2
  echo "Проверьте, что исходники в gui-src собирают исполняемый файл с именем codex-accounts-gui." >&2
  exit 1
fi

say "Сборка Codex Accounts.app"
STAGE_APP="$TMP_DIR/Codex Accounts.app"
RES_DIR="$STAGE_APP/Contents/Resources"
MACOS_DIR="$STAGE_APP/Contents/MacOS"
mkdir -p "$MACOS_DIR" "$RES_DIR"
cp "$GUI_BIN" "$MACOS_DIR/codex-accounts-gui"
chmod 755 "$MACOS_DIR/codex-accounts-gui"

# Иконка из gui-src/assets, если она там есть.
ICON_NAME=""
ICNS_FILE=""
PNG_FILE=""
if [ -d "$GUI_SRC/assets" ]; then
  ICNS_FILE="$(find "$GUI_SRC/assets" -maxdepth 2 -type f -name '*.icns' | sort | head -n 1 || true)"
  if [ -z "$ICNS_FILE" ]; then
    PNG_FILE="$(find "$GUI_SRC/assets" -maxdepth 2 -type f -name '*.png' | sort | head -n 1 || true)"
  fi
fi
if [ -n "$ICNS_FILE" ]; then
  cp "$ICNS_FILE" "$RES_DIR/AppIcon.icns"
  ICON_NAME="AppIcon"
  echo "  иконка: $ICNS_FILE"
elif [ -n "$PNG_FILE" ] && command -v sips >/dev/null 2>&1 && command -v iconutil >/dev/null 2>&1; then
  ICONSET="$TMP_DIR/AppIcon.iconset"
  mkdir -p "$ICONSET"
  _icon_ok=1
  for _size in 16 32 128 256 512; do
    _double=$((_size * 2))
    if ! sips -z "$_size" "$_size" "$PNG_FILE" --out "$ICONSET/icon_${_size}x${_size}.png" >/dev/null 2>&1; then
      _icon_ok=0
      break
    fi
    if ! sips -z "$_double" "$_double" "$PNG_FILE" --out "$ICONSET/icon_${_size}x${_size}@2x.png" >/dev/null 2>&1; then
      _icon_ok=0
      break
    fi
  done
  if [ "$_icon_ok" = "1" ] && iconutil -c icns "$ICONSET" -o "$RES_DIR/AppIcon.icns" >/dev/null 2>&1; then
    ICON_NAME="AppIcon"
    echo "  иконка собрана из $PNG_FILE"
  else
    echo "  ВНИМАНИЕ: не удалось собрать .icns из PNG — приложение будет без иконки."
  fi
fi

{
  cat <<'PLIST_HEAD'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>Codex Accounts</string>
  <key>CFBundleDisplayName</key>
  <string>Codex Accounts</string>
  <key>CFBundleIdentifier</key>
  <string>com.codexaccounts.gui</string>
  <key>CFBundleExecutable</key>
  <string>codex-accounts-gui</string>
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
PLIST_HEAD
  if [ -n "$ICON_NAME" ]; then
    cat <<'PLIST_ICON'
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
PLIST_ICON
  fi
  cat <<'PLIST_TAIL'
</dict>
</plist>
PLIST_TAIL
} > "$STAGE_APP/Contents/Info.plist"

# Ad-hoc подпись (best-effort): помогает macOS относиться к локальной сборке как к обычному .app.
if command -v codesign >/dev/null 2>&1; then
  codesign --force --deep --sign - "$STAGE_APP" >/dev/null 2>&1 || true
fi

mkdir -p "$HOME_DIR/Applications"
rm -rf "$APP_DEST"
cp -R "$STAGE_APP" "$APP_DEST"
chmod 700 "$APP_DEST/Contents/MacOS/codex-accounts-gui" 2>/dev/null || true
xattr -dr com.apple.quarantine "$APP_DEST" 2>/dev/null || true

say "Готово"
echo "Окно аккаунтов собрано: $APP_DEST"
echo ""
echo "Дальше:"
echo "  1) Если приложение не открывается двойным кликом (Gatekeeper, приложение без подписи разработчика),"
echo "     нажмите по нему правой кнопкой → «Открыть» → «Открыть»."
echo "  2) Запустите install.command — он создаст лаунчер ~/Applications/CodexAccounts.app"
echo "     с CODEX_ACCOUNTS_DIR и автозапуск GUI."
echo "  3) Прокси и аккаунты добавляются в окне (proxy.json в ~/Documents/project/codex-accounts)."
