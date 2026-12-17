# Codex Accounts

Пул аккаунтов ChatGPT/Codex для **Ubuntu** и **Windows**: окно управления аккаунтами,
автоматический вход, ротация по лимитам, отдельный прокси на каждый аккаунт и авторемонт.

![Ubuntu 24.04/26.04](https://img.shields.io/badge/Ubuntu-24.04%20%7C%2026.04-E95420?logo=ubuntu&logoColor=white)
![Windows 10/11](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D4?logo=windows&logoColor=white)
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
- **Ротация по лимитам** — локальный роутер `codex-multi-auth` (на Ubuntu порт `45857`,
  на Windows порт выбирается автоматически) сам переключает аккаунты, когда у текущего
  заканчивается лимит.
- **Свой прокси на аккаунт** — при входе аккаунту закрепляется свободный прокси, и дальше
  его запросы идут через этот же прокси.
- **Автосинхронизация входа** — `auth.json` приложения автоматически обновляется из пула,
  а при отзыве токена приложение переключается на рабочий аккаунт.
- **Службы и авторемонт** — systemd-службы для роутера, релея, монитора и вотчдогов;
  при проблеме сторож сам перезапускает нужное и присылает уведомление.

## Требования

- **Ubuntu 24.04 / 26.04** (x86_64) или **Windows 10/11** (x64), доступ в интернет.
- Желательно официальное приложение **ChatGPT/Codex** для Linux (`.deb`):
  скачайте с [openai.com/codex](https://openai.com/codex) и установите.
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

Установщики сами поставят зависимости, скопируют скрипты, создадут службы/автозапуск,
ярлыки, окно аккаунтов и Python-зависимости для авто-входа. Повторный запуск безопасен —
аккаунты, токены, прокси и настройки не затираются.

## Настройка после установки

1. **Окно аккаунтов** откроется само (или перезапустите систему / запустите
   `~/Documents/project/codex-accounts/codex-accounts-gui`).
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
   работать через локальный прокси-релей с портом отладки `9222`.
5. Если что-то не работает — нажмите **«Починить»** в окне аккаунтов: службы, права, прокси
   и приложение будут проверены и перезапущены.

## Службы

| Служба | Назначение |
|---|---|
| `codex-multi-auth-router.service` | Роутер пула аккаунтов, порт `45857` |
| `codex-proxy-relay.service` | Локальный CONNECT-релей на `127.0.0.1:17890` |
| `codex-auth-sync.service` | Синхронизация `~/.codex/auth.json` с пулом |
| `codex-monitor.service` | Проверка состояния и уведомления о проблемах |
| `banner-watchdog.service` | Убирает устаревший баннер лимита в приложении |

## Где что лежит

- Данные аккаунтов: `~/.codex/multi-auth/openai-codex-accounts.json`
- Привязка прокси к аккаунтам: `~/.codex/multi-auth/account-proxies.json`
- Скрипты и конфиги: `~/Documents/project/codex-accounts/`
- Состояние и логи роутера: `~/.local/state/codex-multi-auth/app-bind/`
- Настройки служб: `~/.config/codex-multi-auth/env`
- Выбор версии приложения: `~/.config/codex-accounts/codex-app-version`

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
codex-accounts/         # те же скрипты в рабочей папке проекта
```

## Обновление

```bash
cd codex-accounts
git pull
bash codex-accounts-ubuntu/install.sh
```

## Частые вопросы

- **Прокси не заполнен** — релей не упадёт, но будет отвечать `502`, пока в `proxy.json`
  не появятся настоящие данные.
- **Нет старой версии приложения** — будет использоваться установленная официальная версия.
- **Не скачался браузер для входа** — выполните `python3 -m camoufox fetch` или нажмите
  «Починить» в окне.

## Лицензия

[MIT](LICENSE)
