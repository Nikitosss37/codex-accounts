# Codex Accounts

Пул аккаунтов ChatGPT/Codex для **Ubuntu**, **Windows** и **macOS**: окно управления
аккаунтами, автоматический вход, ротация по лимитам, отдельный прокси на каждый аккаунт
и авторемонт.

![Ubuntu 24.04/26.04](https://img.shields.io/badge/Ubuntu-24.04%20%7C%2026.04-E95420?logo=ubuntu&logoColor=white)
![Windows 10/11](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D4?logo=windows&logoColor=white)
![macOS 12+](https://img.shields.io/badge/macOS-12%2B%20Intel%20%7C%20Apple%20Silicon-000000?logo=apple&logoColor=white)
![Python 3](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Node.js 22+](https://img.shields.io/badge/Node.js-22.19%2B-339933?logo=node.js&logoColor=white)
![License MIT](https://img.shields.io/badge/License-MIT-green.svg)
![No secrets](https://img.shields.io/badge/secrets-not%20in%20repo-blue)

> В репозитории нет аккаунтов, токенов и прокси. Всё личное хранится только на вашем
> компьютере в `~/.codex/` и `~/Documents/project/codex-accounts/`.

## Возможности

- **Окно аккаунтов (GUI)** — список аккаунтов, лимиты 5 часов/неделя, текущий активный
  аккаунт, общий расход лимита и токенов, кнопки входа, удаления, «Починить», бэкапы и отчёт.
- **Автоматический вход** — браузерный вход через прокси (почта → пароль → 2FA → телефон),
  распознавание заблокированных/удалённых аккаунтов, автовход истёкших по одному с паузой.
- **Ротация по лимитам** — локальный роутер `codex-multi-auth` (на Ubuntu порт `45857`;
  на Windows и macOS порт выбирается автоматически — на macOS его назначает официальный
  `rotation bind-app --native`) сам переключает аккаунты, когда у текущего заканчивается
  лимит.
- **Свой прокси на аккаунт** — при входе аккаунту закрепляется свободный прокси, и дальше
  его запросы идут через этот же прокси.
- **Автосинхронизация входа** — `auth.json` приложения автоматически обновляется из пула,
  а при отзыве токена приложение переключается на рабочий аккаунт.
- **Службы и авторемонт** — на Ubuntu systemd-службы и сторож с уведомлениями; на macOS
  пользовательские LaunchAgents с автоперезапуском (KeepAlive) для релея и автосинка,
  а проверка и починка запускаются вручную кнопкой «Починить» или `health-check.py --repair`.

## Требования

- **Ubuntu 24.04 / 26.04** (x86_64), **Windows 10/11** (x64) или **macOS 12+**
  (Intel `x86_64` / Apple Silicon `arm64`), доступ в интернет.
- На macOS права администратора не нужны: Node.js ставится в `~/.local/node`.
  Для авто-входа и функций окна (статус, починка, бэкапы, диагностика) нужен `python3`
  (macOS может предложить установить Command Line Tools).
- Желательно официальное приложение **ChatGPT/Codex**: на Linux — `.deb`, на Windows
  и macOS — версия с [openai.com/codex](https://openai.com/codex).
- **Свои** аккаунты ChatGPT (почта, пароль, TOTP-секрет) и **свой** прокси.

## Установка

### Ubuntu / Linux

```bash
git clone https://github.com/Nikitosss37/codex-accounts.git
bash codex-accounts/codex-accounts-ubuntu/install.sh
```

Или скачайте ZIP (**Code → Download ZIP**), распакуйте и выполните
`bash codex-accounts-ubuntu/install.sh`.

### Windows 10/11

1. Скачайте ZIP (**Code → Download ZIP**) и распакуйте (или `git clone`).
2. Откройте папку `codex-accounts-windows` и запустите **`install.cmd`** двойным кликом.
3. Подробная инструкция — в [codex-accounts-windows/README.md](codex-accounts-windows/README.md).

### macOS (Intel и Apple Silicon)

1. Скачайте ZIP (**Code → Download ZIP**) и распакуйте (или `git clone`).
2. Откройте папку `codex-accounts-macos` и запустите **`install.command`** двойным кликом.
   Если Gatekeeper блокирует запуск — правой кнопкой по файлу → **Открыть**; если Терминал
   пишет `permission denied` — выполните `chmod +x install.command` и повторите.
3. Подробная инструкция (GUI, прокси, LaunchAgents, сборка окна) — в
   [codex-accounts-macos/README.md](codex-accounts-macos/README.md).

Установщики сами поставят зависимости, скопируют скрипты, создадут службы/автозапуск
(systemd на Ubuntu, LaunchAgents на macOS, автозапуск на Windows), ярлыки/окно аккаунтов
и Python-зависимости для авто-входа. Повторный запуск безопасен — аккаунты, токены, прокси
и настройки не затираются. На macOS управляемое приложение и роутер создаёт официальный
пакет `codex-multi-auth` командой `rotation bind-app --native`; окно аккаунтов
собирается локально через `build_gui.command` из исходников в
`codex-accounts-macos/gui-src` (подходит для Intel и Apple Silicon; нужен Rust/cargo).

## Настройка после установки

1. **Окно аккаунтов** откроется само (или перезапустите систему / запустите
   `~/Documents/project/codex-accounts/codex-accounts-gui`; на macOS — также
   `~/Applications/CodexAccounts.app` или управляемое **Codex Multi Auth.app**).
2. **Впишите прокси** в `~/Documents/project/codex-accounts/proxy.json`:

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

3. **Добавьте аккаунты** в окне кнопкой **«+»** (есть массовый режим) — почта, пароль,
   TOTP-секрет (и телефон при необходимости). Вход запустится автоматически, а после него
   `codex-auth-sync` создаст `~/.codex/auth.json`.
4. **Запускайте приложение** через ярлык **ChatGPT** или `~/.local/bin/chatgpt` — оно будет
   работать через локальный прокси-релей с портом отладки `9222`. На macOS запускайте
   установленное приложение Codex/ChatGPT как обычно (роутер прописан в `~/.codex/config.toml`).
5. Если что-то не работает — нажмите **«Починить»** в окне аккаунтов: службы, права, прокси
   (на macOS — LaunchAgents через `health-check.py --repair`) и приложение будут проверены
   и перезапущены.

## Службы

На Ubuntu это systemd user-службы, на macOS — пользовательские LaunchAgents в
`~/Library/LaunchAgents/` (логи в `~/Library/Logs/codex-accounts/`).

| Служба (Ubuntu) | LaunchAgent (macOS) | Назначение |
|---|---|---|
| `codex-multi-auth-router.service` | LaunchAgent создаёт `codex-multi-auth` | Роутер пула аккаунтов; на Ubuntu порт `45857`, на macOS loopback-порт выбирает `rotation bind-app --native` (см. bind-state/`config.toml`) |
| `codex-proxy-relay.service` | `com.codexaccounts.proxy-relay` | Локальный CONNECT-релей на `127.0.0.1:17890` |
| `codex-auth-sync.service` | `com.codexaccounts.auth-sync` | Синхронизация `~/.codex/auth.json` с пулом |
| `codex-monitor.service` | — | Проверка состояния и уведомления о проблемах (Linux) |
| `banner-watchdog.service` | — | Убирает устаревший баннер лимита в приложении (только Linux) |

На macOS при установленном GUI также ставится `com.codexaccounts.gui` (автозапуск окна).
LaunchAgents релея и автосинка перезапускают процесс при падении (KeepAlive); автоматических
уведомлений и перезапуска по сторожу на macOS нет — используйте кнопку «Починить» в окне или
`health-check.py --repair`.

## Где что лежит

- Данные аккаунтов: `~/.codex/multi-auth/openai-codex-accounts.json`
- Привязка прокси к аккаунтам: `~/.codex/multi-auth/account-proxies.json`
- Скрипты и конфиги: `~/Documents/project/codex-accounts/`
- Состояние и логи роутера: `~/.local/state/codex-multi-auth/app-bind/`
- Настройки служб: `~/.config/codex-multi-auth/env`
- Выбор версии приложения: `~/.config/codex-accounts/codex-app-version` (только Linux)
- macOS LaunchAgents: `~/Library/LaunchAgents/com.codexaccounts.*.plist`
- macOS логи служб: `~/Library/Logs/codex-accounts/`
- macOS состояние скриптов: `~/.local/state/codex-accounts/`
- macOS резервные копии и отчёты: `~/Documents/CodexAccountsBackups/`,
  `~/Documents/CodexAccountsReports/`

## Структура репозитория

```text
codex-accounts-ubuntu/
├── install.sh          # установщик для чистой Ubuntu
├── README.md           # подробная инструкция по установке
├── bin/                # готовое окно аккаунтов (GUI)
└── scripts/            # скрипты входа, роутера, мониторинга и бэкапов
codex-accounts-windows/
├── install.cmd / install.ps1  # установщик для Windows 10/11
├── README.md                  # инструкция для Windows
├── bin/                       # окно аккаунтов (exe)
└── scripts/                   # скрипты для Windows
codex-accounts-macos/
├── install.command            # установщик для macOS (без sudo)
├── build_gui.command          # локальная сборка окна аккаунтов (Rust)
├── README.md                  # подробная инструкция для macOS
├── gui-src/                   # исходники окна аккаунтов (Rust), встроены в репозиторий
├── launchagents/              # шаблоны LaunchAgent plist
└── scripts/                   # macOS-адаптации скриптов
codex-accounts/         # те же скрипты в рабочей папке проекта
```

## Обновление

```bash
cd codex-accounts
git pull
bash codex-accounts-ubuntu/install.sh
```

На Windows и macOS скачайте свежий репозиторий заново (или `git pull`) и снова
запустите `install.cmd` / `install.command` двойным кликом.

## Частые вопросы

- **Прокси не заполнен** — релей не упадёт, но будет отвечать `502`, пока в `proxy.json`
  не появятся настоящие данные.
- **Нет старой версии приложения** — будет использоваться установленная официальная версия.
- **Не скачался браузер для входа** — выполните `python3 -m camoufox fetch` или нажмите
  «Починить» в окне.

## Лицензия

[MIT](LICENSE)
