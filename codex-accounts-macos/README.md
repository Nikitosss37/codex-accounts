# Codex Accounts — версия для macOS

Менеджер нескольких аккаунтов ChatGPT/Codex для **macOS (Intel и Apple Silicon)**:
окно со списком аккаунтов и лимитами, роутер пула (loopback-порт выбирает официальный
`codex-multi-auth`, см. bind-state и `~/.codex/config.toml`), локальный
прокси-релей на `127.0.0.1:17890`, автоматический вход через прокси, свой прокси
на каждый аккаунт и автосинхронизация входа.

> В репозитории нет ваших аккаунтов, токенов и прокси. Всё личное создаётся
> локально в `~/.codex/` и `~/Documents/project/codex-accounts/`.

## Что нужно

- macOS 12+ (Intel `x86_64` или Apple Silicon `arm64`), доступ в интернет.
- **Свои** аккаунты ChatGPT (почта, пароль, TOTP-секрет) и **свой** прокси.
- Желательно официальное приложение **Codex/ChatGPT** для macOS
  ([openai.com/codex](https://openai.com/codex)).
- Права администратора **не нужны**: Node.js ставится в `~/.local/node`, пакет
  `codex-multi-auth` — в пользовательский npm-prefix.

Само окно аккаунтов — нативная программа на Rust, но проверка состояния, починка,
резервные копии, диагностика и авто-вход запускают Python-скрипты. Для них нужен
`python3` (на чистом Mac macOS сама может предложить окном установить **Command Line
Tools** — согласитесь и дождитесь установки; либо поставьте Python 3 с
[python.org](https://www.python.org/downloads/macos/)). Без Python окно откроется,
но индикаторы состояния и функции починки, бэкапов, диагностики и авто-входа будут
недоступны; релей, автосинк и авто-вход без `python3` тоже не работают.

## Установка

1. Скачайте репозиторий: на GitHub **Code → Download ZIP**, распакуйте в удобную
   папку. Или склонируйте:
   ```bash
   git clone https://github.com/Nikitosss37/codex-accounts.git
   ```
2. Откройте папку `codex-accounts-macos`.
3. Запустите **`install.command`** двойным кликом (откроется Терминал и покажет
   ход установки).
   - Если macOS пишет, что файл нельзя открыть (Gatekeeper): нажмите по
     `install.command` правой кнопкой → **Открыть** → **Открыть**.
   - Если Терминал пишет `permission denied`: выполните в Терминале
     `chmod +x install.command` и снова запустите двойным кликом.
4. Дождитесь надписи **«Готово»**. Повторный запуск `install.command` безопасен:
   пул аккаунтов, `proxy.json`, `config.toml` и токены не затираются, а скрипты
   и LaunchAgents обновляются.

## Что установщик делает сам

- Скачивает официальный Node.js `v22.24.0` (`darwin-arm64` или `darwin-x64`) в
  `~/.local/node`, сверяет SHA-256 по `SHASUMS256.txt` с nodejs.org (при несовпадении
  установка останавливается) и прописывает PATH в `~/.zprofile` и `~/.bash_profile`.
- Ставит npm-пакет `codex-multi-auth` (без sudo) и применяет патч «свой прокси
  на каждый аккаунт», если нашёл `proxy-fetch.js`.
- Создаёт безопасные папки (`chmod 700`): `~/.codex/`, `~/.codex/multi-auth/`,
  `~/Documents/project/codex-accounts/`, `~/Library/Logs/codex-accounts/`.
- Создаёт **пустой** пул аккаунтов `~/.codex/multi-auth/openai-codex-accounts.json`,
  пустой `accounts.txt`, шаблон `proxy.json` (заглушки `HOST/PORT/USER/PASS`) и
  `~/.codex/config.toml` (если его ещё не было).
- Привязывает приложение к роутеру официальной командой
  `codex-multi-auth rotation bind-app --native` — на macOS она сама создаёт
  LaunchAgent роутера и управляемое приложение **Codex Multi Auth.app**, а также
  автоматически выбирает loopback-порт роутера (фактический порт — в bind-state и
  `~/.codex/config.toml`).
  Если версия пакета не поддерживает эту команду, установщик остановится с
  понятной ошибкой — обновите `codex-multi-auth` и повторите запуск.
- Копирует скрипты в `~/Documents/project/codex-accounts/`.
- Ставит пользовательские LaunchAgents в `~/Library/LaunchAgents/`:
  `com.codexaccounts.proxy-relay`, `com.codexaccounts.auth-sync` и (если есть GUI)
  `com.codexaccounts.gui`.
- Best-effort ставит Python-пакет `camoufox[geoip]` и скачивает браузер для
  авто-входа. Если это не удалось — установка не прерывается, но появится
  предупреждение; авто-вход может не работать до установки camoufox.

## Окно аккаунтов (GUI)

В репозитории нет готового mac-бинарника (не кладём поддельный Linux-файл).
Есть два способа получить окно:

1. **Управляемое приложение Codex Multi Auth.app** — его создаёт официальный
   `codex-multi-auth` при `rotation bind-app --native` (ищите в `~/Applications`
   или в `~/Library/Application Support`; установщик печатает подсказку).
2. **Собрать локально (Intel и Apple Silicon):** двойной клик по **`build_gui.command`**.
   Нужен установленный Rust/cargo; скрипт использует исходники из
   `codex-accounts-macos/gui-src` рядом с собой (сеть и `git` не нужны), выполняет
   `cargo build --release`, собирает `.app` с иконкой из `gui-src/assets` (если она
   есть) и ставит `~/Applications/Codex Accounts.app`. Если папки `gui-src` нет,
   скрипт остановится с понятной ошибкой. После сборки снова запустите
   `install.command`.

Приложение собрано без подписи разработчика. Если macOS блокирует запуск:
правой кнопкой по приложению → **Открыть** → **Открыть**. Запускать окно можно
через `~/Applications/CodexAccounts.app` (экспортирует `CODEX_ACCOUNTS_DIR`),
через `~/Applications/Codex Accounts.app` или через лаунчер
`~/Documents/project/codex-accounts/codex-accounts-gui`.

## После установки

1. **Впишите свой прокси** в `~/Documents/project/codex-accounts/proxy.json`:
   ```json
   {
       "server": "http://HOST:PORT",
       "username": "USER",
       "password": "PASS"
   }
   ```
   Для нескольких прокси (по одному на аккаунт) создайте рядом `proxies.json`:
   ```json
   [
     { "server": "http://host1:port1", "username": "user1", "password": "pass1" },
     { "server": "http://host2:port2", "username": "user2", "password": "pass2" }
   ]
   ```
2. **Откройте окно аккаунтов** (`~/Applications/CodexAccounts.app` или
   управляемое Codex Multi Auth.app) и добавьте аккаунты кнопкой **«+»**
   (есть массовый режим): почта, пароль, TOTP-секрет, при необходимости телефон.
   Вход через прокси выполнится автоматически; после него `auth-sync` создаст
   `~/.codex/auth.json`.
3. **Запускайте приложение Codex/ChatGPT** как обычно — `~/.codex/config.toml`
   направляет его на локальный роутер (loopback-порт выбирает официальный
   `codex-multi-auth rotation bind-app --native`; смотрите bind-state и
   `~/.codex/config.toml`), а `auth-sync` держит вход в приложении
   синхронизированным с пулом.
4. Если что-то не работает — нажмите **«Починить»** в окне (вызывает
   `health-check.py --repair --json`) или перезапустите `install.command`.

## Службы (LaunchAgents) и логи

| LaunchAgent (`~/Library/LaunchAgents/`) | Назначение |
|---|---|
| `com.codexaccounts.proxy-relay.plist` | Локальный CONNECT-релей `127.0.0.1:17890` (KeepAlive) |
| `com.codexaccounts.auth-sync.plist` | Синхронизация `~/.codex/auth.json` с пулом (KeepAlive) |
| `com.codexaccounts.gui.plist` | Автозапуск окна аккаунтов (если GUI установлено) |

- Логи: `~/Library/Logs/codex-accounts/*.out.log`, `*.err.log`.
- Логи/состояние скриптов: `~/.local/state/codex-accounts/`
  (`proxy-relay.log`, `auth-sync.log`, `auth-sync-state.json`).
- Роутер (`codex-multi-auth`), его LaunchAgent и управляемое приложение
  создаёт и обслуживает официальный пакет; на macOS команда
  `rotation bind-app --native` сама выбирает loopback-порт роутера (не
  фиксированный `45857`). Фактический порт смотрите в bind-state
  (`runtime-rotation-app-bind.json`) и `~/.codex/config.toml`.
- LaunchAgents релея и автосинка перезапускают процесс при падении (KeepAlive),
  но не шлют уведомлений; проверка и починка запускаются вручную кнопкой
  «Починить» или `health-check.py --repair`.

Проверка вручную из Терминала (необязательно, окно умеет само):
```bash
python3 ~/Documents/project/codex-accounts/health-check.py --json
python3 ~/Documents/project/codex-accounts/health-check.py --repair --json
```

## Где что лежит

- Пул аккаунтов: `~/.codex/multi-auth/openai-codex-accounts.json`
- Привязка прокси к аккаунтам: `~/.codex/multi-auth/account-proxies.json`
- Вход приложения: `~/.codex/auth.json`
- Конфиг приложения: `~/.codex/config.toml`
- Скрипты и конфиги (`proxy.json`, `proxies.json`, `accounts.txt`):
  `~/Documents/project/codex-accounts/`
- LaunchAgents: `~/Library/LaunchAgents/com.codexaccounts.*.plist`
- Логи LaunchAgents: `~/Library/Logs/codex-accounts/`
- Состояние и логи скриптов: `~/.local/state/codex-accounts/`
- Состояние роутера (bind-state): `~/.local/state/codex-multi-auth/app-bind/`
  (либо `~/.codex/multi-auth/app-bind/`, смотря куда положил пакет)
- Резервные копии: `~/Documents/CodexAccountsBackups/`
- Диагностика: `~/Documents/CodexAccountsReports/`

## Скрипты: что общее с Linux, а что только для Linux

Перенесены и работают на macOS: `proxy-relay.py`,
`apply-per-account-proxy-patch.py`, `auto-login.py`, `totp.py`,
`fivesim_api.py`, `sms_service.py`.
Для macOS адаптированы: `auth-sync.py` (перезапуск приложения через
`open -a`/`os.kill`, уведомления через `osascript`), `health-check.py`
(включая проверки `app` и `internet`), `backup.py`, `diagnostics.py`.
Добавлен macOS-совместимый `version-switch.py`: он показывает версию
установленного Codex/ChatGPT.app (или `macOS`) для GUI, но не переключает
версии — переключение old/new есть только в Linux-версии.

Не переносились Linux-специфичные вещи: переключение версий `.deb`-пакета
ChatGPT для Linux и авторемонт через `systemd`. На macOS службы — это
**LaunchAgents** (KeepAlive для релея и автосинка), а починка — вручную:
`health-check.py --repair` / кнопка «Починить».

## Обновление

Скачайте свежий репозиторий заново (или `git pull`) и снова запустите
`install.command`. Если вы собирали GUI через `build_gui.command` или меняли
скрипты — после обновления пересоберите GUI / перезапустите `install.command`.

## Если что-то не работает

- **Прокси не заполнен** — релей не падает, но отвечает `502`, пока в
  `proxy.json` не появятся настоящие `server/username/password`.
- **macOS просит Command Line Tools** — это для `python3`/`git`; согласитесь на
  установку или поставьте Python 3 с python.org и повторите `install.command`.
- **Не скачался браузер для авто-входа** — выполните
  `python3 -m camoufox fetch` или переустановите `camoufox[geoip]`, затем
  нажмите «Починить».
- **`rotation bind-app --native` не поддерживается** — обновите пакет:
  `npm install -g codex-multi-auth`, затем снова `install.command`.
- **Приложение не открывается** — правой кнопкой → «Открыть» (приложение без
  подписи разработчика).
- **Логи:** `~/Library/Logs/codex-accounts/`,
  `~/.local/state/codex-accounts/`, отчёт диагностики сохраняется в
  `~/Documents/CodexAccountsReports/`.
