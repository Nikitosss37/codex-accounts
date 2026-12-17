# Codex Accounts для Windows

Пул аккаунтов ChatGPT/Codex для Windows 10/11: окно управления аккаунтами,
автоматический вход, ротация по лимитам, свой прокси на каждый аккаунт и сторож,
который держит роутер и приложение живыми.

> В репозитории нет аккаунтов, токенов и прокси — всё личное создаётся локально.

## Что нужно

- Windows 10 или 11 (x64), доступ в интернет.
- Желательно официальное приложение **ChatGPT/Codex** для Windows
  ([openai.com/codex](https://openai.com/codex)) — установите его как обычно.
- **Свои** аккаунты ChatGPT (почта, пароль, TOTP-секрет) и **свой** прокси.

Python 3.10+ и Node.js 22.19+ установщик поставит сам через `winget` (если их нет).

## Установка

1. Скачайте репозиторий (**Code → Download ZIP**) и распакуйте, либо:

   ```powershell
   git clone https://github.com/Nikitosss37/codex-accounts.git
   ```

2. Откройте папку `codex-accounts-windows` и запустите **`install.cmd`**
   двойным кликом (окно установки покажет ход и результат).
   Если Windows покажет предупреждение SmartScreen про неизвестного издателя —
   нажмите «Подробнее» → «Выполнить в любом случае».
3. После установки откроется окно аккаунтов. Впишите свой прокси в
   `%USERPROFILE%\Documents\project\codex-accounts\proxy.json`:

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

4. Добавьте аккаунты в окне кнопкой **«+»** (есть массовый режим) — почта, пароль,
   TOTP-секрет (и телефон при необходимости). Вход выполнится автоматически.
5. Запускайте приложение **ChatGPT** как обычно — запросы идут через локальный
   роутер (порт выбирается установщиком автоматически и прописывается в `config.toml`). После первого входа сторож сам создаст
   `%USERPROFILE%\.codex\auth.json` для приложения.

Повторный запуск `install.cmd` безопасен: аккаунты, токены, прокси и
`config.toml` не затираются, а скрипты и окно обновляются.

## Что установщик делает сам

- Ставит при необходимости Python 3.12 и Node.js LTS через `winget`.
- Ставит пакет `codex-multi-auth` и применяет патч: каждый аккаунт ходит через
  свой прокси (и при входе, и при работе).
- Копирует скрипты и окно `codex-accounts-gui.exe` в
  `%USERPROFILE%\Documents\project\codex-accounts\`.
- Создаёт/дополняет `config.toml` маршрутом через локальный роутер, пустой пул аккаунтов,
  шаблоны `proxy.json` и `accounts.txt`.
- Ставит Python-зависимости для входа (`camoufox` с браузером), если их нет.
- Настраивает автозапуск: роутер, сторож и окно аккаунтов стартуют при входе в Windows.
- Создаёт ярлыки **Codex Accounts** на рабочем столе и в меню «Пуск».

## Где что лежит

- Окно аккаунтов: `%USERPROFILE%\Documents\project\codex-accounts\codex-accounts-gui.exe`
- Скрипты и конфиги: `%USERPROFILE%\Documents\project\codex-accounts\`
- Данные аккаунтов: `%USERPROFILE%\.codex\multi-auth\openai-codex-accounts.json`
- Вход приложения: `%USERPROFILE%\.codex\auth.json`
- Состояние и логи роутера: `%USERPROFILE%\.codex\multi-auth\app-bind\`
- Настройки приложения: `%USERPROFILE%\.codex\config.toml`

## Обновление

Скачайте свежий репозиторий (или `git pull`) и снова запустите `install.cmd`.

## Если что-то не работает

- Проверьте, что в `proxy.json` вписаны реальные данные вместо `HOST/USER/PASS`.
- Перезапустите компьютер или снова запустите `install.cmd`.
- Логи: `%USERPROFILE%\.codex\multi-auth\app-bind\router-watchdog.log` и
  `runtime-rotation-app-router.log`.
