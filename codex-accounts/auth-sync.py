#!/usr/bin/env python3
"""Фоновый автосинк auth.json приложения Codex с пулом аккаунтов роутера.

Следит, чтобы ~/.codex/auth.json совпадал с токенами аккаунта в пуле
(openai-codex-accounts.json), проверяет токен через закреплённый за аккаунтом
прокси (account-proxies.json, codex-probe.mjs; без привязки — локальный relay
как крайний вариант) и при 401/403 переключает приложение на первый рабочий
аккаунт из пула с наименьшим расходом квоты, после чего перезапускает
приложение Codex.

Запуск:
  python3 auth-sync.py --once   # один цикл и выход
  python3 auth-sync.py --loop   # бесконечный цикл (default, sleep 90с)
"""

import argparse
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

HOME = Path(os.environ.get("HOME") or Path.home())
UID = os.getuid() if hasattr(os, "getuid") else 1000


def _account_proxies_path():
    override = os.environ.get("ACCOUNT_PROXIES_PATH")
    if override:
        return Path(override).expanduser()
    multi_dir = os.environ.get("CODEX_MULTI_AUTH_DIR")
    if multi_dir:
        return Path(multi_dir).expanduser() / "account-proxies.json"
    return HOME / ".codex/multi-auth/account-proxies.json"


AUTH_PATH = Path(os.environ.get("AUTH_PATH") or (HOME / ".codex/auth.json"))
POOL_PATH = Path(
    os.environ.get("POOL_PATH")
    or (HOME / ".codex/multi-auth/openai-codex-accounts.json")
)
QUOTA_PATH = Path(
    os.environ.get("QUOTA_PATH")
    or (HOME / ".codex/multi-auth/quota-cache.json")
)
ACCOUNT_PROXIES_PATH = _account_proxies_path()
RELAY_URL = os.environ.get("RELAY_URL") or "http://127.0.0.1:17890"
STATE_DIR = Path(
    os.environ.get("STATE_DIR_OVERRIDE") or (HOME / ".local/state/codex-accounts")
)
LOG_FILE = STATE_DIR / "auth-sync.log"
STATE_FILE = STATE_DIR / "auth-sync-state.json"

ME_URL = "https://chatgpt.com/backend-api/me"
USER_AGENT = "Codex/26.1209.41427"
PROBE_HELPER = Path(__file__).resolve().parent / "codex-probe.mjs"
PROBE_TIMEOUT = 8.0
SLEEP_SECONDS = 90
LOG_MAX_BYTES = 1024 * 1024
BACKUP_KEEP = 3
FAILURE_NOTIFY_COOLDOWN = 30 * 60
SUCCESS_NOTIFY_COOLDOWN = 30 * 60
MISSING_LOG_COOLDOWN = 300
# Переключать аккаунт приложения ДО полного исчерпания лимита:
# при использовании >= порога(auth-sync) auth.json уходит на следующий аккаунт,
# оставляя 1-2% запаса. Настраивается через AUTH_SYNC_SWITCH_AT_PERCENT.
SWITCH_AT_PERCENT = int(os.environ.get("AUTH_SYNC_SWITCH_AT_PERCENT") or "98")
_MISSING_LOG_TS = {}
TARGET_MARKERS = ("/ChatGPT", "chatgpt-26.1209", "/usr/lib/chatgpt/")
SKIP_BASENAMES = {
    "python",
    "python3",
    "bash",
    "sh",
    "dash",
    "zsh",
    "fish",
}


def now_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + (
        f"{datetime.now(timezone.utc).microsecond // 1000:03d}Z"
    )


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mask_email(email):
    text = str(email or "").strip()
    if not text:
        return "(без email)"
    if "@" in text:
        local, domain = text.split("@", 1)
        keep = local[:2] if len(local) > 2 else local[:1]
        return f"{keep}***@{domain}"
    return text[:2] + "***"


# --------------------------------------------------------------------------
# Логирование и состояние
# --------------------------------------------------------------------------

def log(message):
    line = f"{now_utc()} {message}\n"
    try:
        if STATE_DIR.is_symlink():
            return
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(STATE_DIR, 0o700)
        except OSError:
            pass
        if LOG_FILE.is_symlink():
            return
        try:
            if LOG_FILE.stat().st_size > LOG_MAX_BYTES:
                os.replace(LOG_FILE, LOG_FILE.with_name(LOG_FILE.name + ".1"))
        except FileNotFoundError:
            pass
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(LOG_FILE, flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return
            os.fchmod(fd, 0o600)
            os.write(fd, line.encode("utf-8", "replace"))
        finally:
            os.close(fd)
    except Exception:
        pass


def log_throttled(key, message, cooldown=MISSING_LOG_COOLDOWN):
    now = time.time()
    if now - float(_MISSING_LOG_TS.get(key) or 0) >= cooldown:
        _MISSING_LOG_TS[key] = now
        log(message)


def load_state():
    default = {
        "last_status": "",
        "last_check_at": "",
        "last_ok_at": "",
        "last_switch_at": "",
        "last_switch_email": "",
        "last_switch_notify_ts": 0,
        "last_failure_at": "",
        "last_failure_notify_ts": 0,
    }
    try:
        data = json.loads(Path(STATE_FILE).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key in default:
                if key in data:
                    default[key] = data[key]
    except Exception:
        pass
    return default


def atomic_write_json(path, payload, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        try:
            os.chmod(path, mode)
        except OSError:
            pass
        try:
            dfd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def save_state(state):
    try:
        atomic_write_json(STATE_FILE, state, 0o600)
    except Exception:
        pass


# --------------------------------------------------------------------------
# Уведомления и перезапуск приложения
# --------------------------------------------------------------------------

def build_gui_env():
    env = os.environ.copy()
    env["HOME"] = str(HOME)
    env.setdefault("DISPLAY", ":1")
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{UID}")
    if not env.get("DBUS_SESSION_BUS_ADDRESS"):
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{UID}/bus"
    return env


def notify_send(title, body, urgency="normal"):
    """Показать desktop-уведомление. Никогда не бросает исключений."""
    urgency = "critical" if urgency == "critical" else "normal"
    env = build_gui_env()
    notify_bin = shutil.which("notify-send") or (
        "/usr/bin/notify-send" if os.path.exists("/usr/bin/notify-send") else None
    )
    if notify_bin:
        try:
            proc = subprocess.run(
                [
                    notify_bin,
                    "--app-name=Codex Accounts",
                    f"--urgency={urgency}",
                    "--expire-time=8000",
                    title,
                    body,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=8,
            )
            if proc.returncode == 0:
                return True
        except Exception:
            pass
    return False


def _proc_snapshot():
    me = os.getpid()
    procs = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return procs
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == me:
            continue
        try:
            st = os.stat(f"/proc/{pid}")
            if st.st_uid != UID:
                continue
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        argv = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        if not argv:
            continue
        base = os.path.basename(argv[0])
        if base in SKIP_BASENAMES or base.startswith("python"):
            continue
        cmdline = " ".join(argv)
        if any(marker in cmdline for marker in TARGET_MARKERS):
            procs.append(pid)
    return procs


def find_app_processes():
    return _proc_snapshot()


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def restart_app():
    """Перезапустить приложение Codex. Возвращает True при успехе."""
    pids = find_app_processes()
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + 3.0
    while time.time() < deadline:
        if not any(_pid_alive(pid) for pid in pids):
            break
        time.sleep(0.15)
    for pid in pids:
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    time.sleep(0.3)

    launcher = HOME / ".local/bin/chatgpt"
    if not launcher.exists():
        log("restart: не найден ~/.local/bin/chatgpt")
        return False
    env = build_gui_env()
    env["PATH"] = f"{HOME / '.local/bin'}:{env.get('PATH', '/usr/bin:/bin')}"
    env["HOME"] = str(HOME)
    try:
        subprocess.Popen(
            [str(launcher)],
            env=env,
            cwd=str(HOME),
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        log(f"restart: ошибка запуска chatgpt: {type(exc).__name__}")
        return False

    deadline = time.time() + 8.0
    while time.time() < deadline:
        if find_app_processes():
            return True
        time.sleep(0.25)
    return False


# --------------------------------------------------------------------------
# Прокси аккаунтов и проверка токена
# --------------------------------------------------------------------------

def sanitize_proxy_url(proxy_url):
    """Только scheme://host[:port] для логов; учётные данные не возвращаются."""
    text = str(proxy_url or "").strip()
    if not text:
        return "(без прокси)"
    try:
        candidate = text if "://" in text else "http://" + text
        parts = urlsplit(candidate)
        host = parts.hostname or ""
        if not host:
            return "(некорректный прокси)"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = parts.port
        hostport = f"{host}:{port}" if port else host
        return f"{parts.scheme or 'http'}://{hostport}"
    except Exception:
        return "(некорректный прокси)"


def load_account_proxies(path=None):
    """Прочитать привязки email -> URL прокси; служебные ключи '_' игнорируются."""
    try:
        raw = Path(path or ACCOUNT_PROXIES_PATH).read_text(encoding="utf-8-sig")
        data = json.loads(raw)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    result = {}
    for key, value in data.items():
        if not isinstance(key, str) or key.startswith("_"):
            continue
        email = key.strip().lower()
        if not email or not isinstance(value, str):
            continue
        proxy_url = value.strip()
        if not proxy_url:
            continue
        if "://" not in proxy_url:
            proxy_url = "http://" + proxy_url
        result[email] = proxy_url
    return result


def resolve_account_proxy(email, path=None):
    want = str(email or "").strip().lower()
    if not want:
        return None
    return load_account_proxies(path).get(want)


def _find_node_binary():
    for candidate in (HOME / ".local/node/bin/node",):
        try:
            if candidate.is_file() and os.access(str(candidate), os.X_OK):
                return str(candidate)
        except OSError:
            continue
    return shutil.which("node")


def _probe_status_from_code(code):
    try:
        value = int(code)
    except (TypeError, ValueError):
        return "unknown"
    if 200 <= value < 300:
        return "valid"
    if value in (401, 403):
        return "invalid"
    return "unknown"


def _probe_with_node(headers, proxy_url, timeout):
    """Вернуть dict {ok,status,error?} или None, если helper недоступен/сломан."""
    node = _find_node_binary()
    helper = PROBE_HELPER
    if not node or not helper.is_file():
        return None
    payload = {
        "url": ME_URL,
        "method": "GET",
        "headers": headers,
        "timeout_ms": int(max(1.0, float(timeout)) * 1000),
    }
    if proxy_url:
        payload["proxy"] = proxy_url
    env = os.environ.copy()
    env["NODE_NO_WARNINGS"] = "1"
    try:
        proc = subprocess.run(
            [node, str(helper)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            timeout=max(1.0, float(timeout)) + 5.0,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        return None
    try:
        data = json.loads(lines[-1])
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _probe_with_urllib(headers, proxy_url, timeout):
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    )
    req = urllib.request.Request(ME_URL, headers=headers, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            code = getattr(resp, "status", None) or resp.getcode()
            return _probe_status_from_code(code)
    except urllib.error.HTTPError as exc:
        return _probe_status_from_code(getattr(exc, "code", None))
    except Exception:
        return "unknown"


def probe_token(access_token, account_id, email=None, timeout=PROBE_TIMEOUT):
    """Вернуть 'valid' (2xx), 'invalid' (401/403) или 'unknown'.

    Запрос идёт через прокси, закреплённый за email аккаунта
    (account-proxies.json), с помощью codex-probe.mjs (Node/undici).
    Если привязки нет — как крайний вариант используется локальный relay.
    """
    if not access_token:
        return "invalid"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if account_id:
        headers["ChatGPT-Account-ID"] = str(account_id)

    account_proxy = resolve_account_proxy(email)
    if account_proxy:
        proxy_url = account_proxy
    else:
        email_key = str(email or "").strip().lower() or "-"
        log_throttled(
            f"proxy_missing:{email_key}",
            f"для {mask_email(email)} нет привязки прокси — использую relay как крайний вариант",
        )
        proxy_url = RELAY_URL

    result = _probe_with_node(headers, proxy_url, timeout)
    if result is not None:
        status_code = result.get("status")
        if not status_code:
            return "unknown"
        return _probe_status_from_code(status_code)

    log_throttled(
        "probe_helper_unavailable",
        "codex-probe.mjs или node недоступен — проверяю токен через urllib "
        f"({sanitize_proxy_url(proxy_url)})",
    )
    return _probe_with_urllib(headers, proxy_url, timeout)


# --------------------------------------------------------------------------
# Работа с auth.json и пулом
# --------------------------------------------------------------------------

def read_json_file(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        return None
    except Exception:
        return None
    return None


def find_pool_account(pool, auth):
    accounts = pool.get("accounts") if isinstance(pool, dict) else None
    if not isinstance(accounts, list):
        return None
    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    auth_email = str(auth.get("email") or "").strip().lower()
    auth_account_id = str(tokens.get("account_id") or "").strip()
    # Сначала точное совпадение по account_id, затем по email.
    if auth_account_id:
        for acc in accounts:
            if not isinstance(acc, dict):
                continue
            if str(acc.get("accountId") or "").strip() == auth_account_id:
                return acc
    if auth_email:
        for acc in accounts:
            if not isinstance(acc, dict):
                continue
            if str(acc.get("email") or "").strip().lower() == auth_email:
                return acc
    return None


def tokens_differ(pool_account, auth):
    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    pool_access = pool_account.get("accessToken")
    pool_refresh = pool_account.get("refreshToken")
    pool_account_id = pool_account.get("accountId")
    if pool_access and tokens.get("access_token") != pool_access:
        return True
    if pool_refresh and tokens.get("refresh_token") != pool_refresh:
        return True
    if pool_account_id and str(tokens.get("account_id") or "") != str(pool_account_id):
        return True
    return False


def build_auth_from_account(auth, account):
    old_tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    tokens = {}
    for key in ("oauth_provenance", "login_owner_id"):
        if key in old_tokens:
            tokens[key] = old_tokens[key]
    access = account.get("accessToken")
    refresh = account.get("refreshToken")
    tokens["id_token"] = access
    tokens["access_token"] = access
    tokens["refresh_token"] = refresh if refresh is not None else old_tokens.get("refresh_token", "")
    tokens["account_id"] = account.get("accountId") or old_tokens.get("account_id")
    new_auth = dict(auth)
    new_auth["auth_mode"] = "chatgpt"
    new_auth["OPENAI_API_KEY"] = None
    new_auth["tokens"] = tokens
    new_auth["email"] = account.get("email") or auth.get("email")
    new_auth["last_refresh"] = now_iso()
    new_auth["codexMultiAuthSyncVersion"] = int(time.time() * 1000)
    return new_auth


def backup_auth_file(auth_path):
    auth_path = Path(auth_path)
    if not auth_path.exists():
        return
    try:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = auth_path.with_name(f"{auth_path.name}.bak-authsync-{stamp}")
        data = auth_path.read_bytes()
        fd = os.open(str(backup), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        backups = sorted(
            auth_path.parent.glob(f"{auth_path.name}.bak-authsync-*"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in backups[BACKUP_KEEP:]:
            try:
                old.unlink()
            except OSError:
                pass
    except Exception:
        pass


def write_auth(auth_path, auth_data):
    auth_path = Path(auth_path)
    backup_auth_file(auth_path)
    atomic_write_json(auth_path, auth_data, 0o600)


def load_quota():
    data = read_json_file(QUOTA_PATH)
    return data if isinstance(data, dict) else {}


def quota_sort_key(account, quota):
    account_id = str(account.get("accountId") or "")
    email = str(account.get("email") or "").strip().lower()
    entry = None
    by_id = quota.get("byAccountId") if isinstance(quota.get("byAccountId"), dict) else {}
    by_email = quota.get("byEmail") if isinstance(quota.get("byEmail"), dict) else {}
    if account_id and isinstance(by_id.get(account_id), dict):
        entry = by_id[account_id]
    elif email and isinstance(by_email.get(email), dict):
        entry = by_email[email]
    if not entry:
        return (1, 0.0, 0.0)
    secondary = entry.get("secondary") if isinstance(entry.get("secondary"), dict) else {}
    primary = entry.get("primary") if isinstance(entry.get("primary"), dict) else {}
    sec = secondary.get("usedPercent")
    pri = primary.get("usedPercent")
    if not isinstance(sec, (int, float)) and not isinstance(pri, (int, float)):
        return (1, 0.0, 0.0)
    sec_val = float(sec) if isinstance(sec, (int, float)) else 101.0
    pri_val = float(pri) if isinstance(pri, (int, float)) else 101.0
    return (0, sec_val, pri_val)


def select_candidates(pool, auth, quota):
    accounts = pool.get("accounts") if isinstance(pool, dict) else None
    if not isinstance(accounts, list):
        return []
    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    current_email = str(auth.get("email") or "").strip().lower()
    current_account_id = str(tokens.get("account_id") or "").strip()
    candidates = []
    for acc in accounts:
        if not isinstance(acc, dict):
            continue
        if not acc.get("accessToken") or not acc.get("accountId") or not acc.get("email"):
            continue
        if acc.get("authInvalidatedAt"):
            continue
        if acc.get("authInvalidationErrorCode"):
            continue
        if acc.get("cooldownReason") == "auth-failure":
            continue
        if acc.get("enabled") is False:
            continue
        email = str(acc.get("email") or "").strip().lower()
        if current_email and email == current_email:
            continue
        if not current_email and current_account_id and str(acc.get("accountId")) == current_account_id:
            continue
        candidates.append(acc)
    candidates.sort(key=lambda acc: quota_sort_key(acc, quota))
    return candidates


# --------------------------------------------------------------------------
# Основной цикл
# --------------------------------------------------------------------------

CREATE_RETRY_COOLDOWN = 300


def _pool_signature():
    try:
        st = os.stat(POOL_PATH)
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return ""


def _create_auth_from_pool(pool):
    """Создать auth.json из первого рабочего аккаунта пула (когда auth.json нет)."""
    accounts = pool.get("accounts") if isinstance(pool, dict) else None
    if not isinstance(accounts, list) or not accounts:
        log_throttled("pool_empty", f"пул аккаунтов пуст: {POOL_PATH}")
        return False
    state = load_state()
    sig = _pool_signature()
    now_ts = time.time()
    if (
        state.get("last_status") == "no_valid_account"
        and state.get("last_create_pool_sig") == sig
        and now_ts - float(state.get("last_create_attempt_ts") or 0) < CREATE_RETRY_COOLDOWN
    ):
        return True
    quota = load_quota()
    candidates = select_candidates(pool, {}, quota)
    chosen = None
    for acc in candidates:
        result = probe_token(
            acc.get("accessToken"),
            acc.get("accountId"),
            email=acc.get("email"),
        )
        if result == "valid":
            chosen = acc
            break
        if result == "invalid":
            log(f"кандидат отклонён: {mask_email(acc.get('email'))}")
        else:
            log(f"кандидат unknown (пропущен): {mask_email(acc.get('email'))}")

    state["last_create_attempt_ts"] = int(now_ts)
    state["last_create_pool_sig"] = sig
    if chosen is None:
        log("рабочий аккаунт в пуле не найден")
        state["last_status"] = "no_valid_account"
        state["last_check_at"] = now_iso()
        state["last_failure_at"] = now_iso()
        if now_ts - float(state.get("last_failure_notify_ts") or 0) >= FAILURE_NOTIFY_COOLDOWN:
            notify_send(
                "Не удалось найти рабочий аккаунт",
                "Все аккаунты Codex в пуле недействительны или недоступны",
                urgency="critical",
            )
            state["last_failure_notify_ts"] = int(now_ts)
        save_state(state)
        return True

    try:
        new_auth = build_auth_from_account({}, chosen)
        write_auth(AUTH_PATH, new_auth)
    except Exception as exc:
        log(f"ошибка создания auth.json: {type(exc).__name__}")
        return True

    chosen_email = chosen.get("email")
    log(f"создан auth.json для {mask_email(chosen_email)}")

    now_ts = time.time()
    same_recent = (
        state.get("last_switch_email") == str(chosen_email or "").strip().lower()
        and now_ts - float(state.get("last_switch_notify_ts") or 0) < SUCCESS_NOTIFY_COOLDOWN
    )
    if not same_recent:
        notify_send(
            "Аккаунт Codex обновлён",
            f"Приложение переключено на рабочий аккаунт {mask_email(chosen_email)}",
            urgency="normal",
        )
        state["last_switch_notify_ts"] = int(now_ts)
    state["last_switch_email"] = str(chosen_email or "").strip().lower()
    state["last_switch_at"] = now_iso()
    state["last_status"] = "created"
    state["last_check_at"] = now_iso()

    restarted = restart_app()
    if restarted:
        log("перезапуск приложения Codex: success")
    else:
        log("перезапуск приложения Codex: fail")
    save_state(state)
    return True


def refresh_quota_via_cli():
    """Обновить квоты через codex-ma limits --refresh (пишет quota-cache.json).

    Возвращает True при успехе; при неудаче используется кэш как есть.
    """
    codex_ma = shutil.which("codex-ma")
    if not codex_ma:
        node = _find_node_binary()
        if node:
            candidate = Path(str(node)).parent / "codex-ma"
            if candidate.exists():
                codex_ma = str(candidate)
    if not codex_ma:
        return False
    try:
        res = subprocess.run(
            [codex_ma, "limits", "--json", "--refresh"],
            capture_output=True,
            text=True,
            timeout=90,
        )
        return res.returncode == 0
    except Exception:
        return False


def current_usage_percent(quota, account_id, email):
    """Использование аккаунта: max(5h, week) в процентах; None — нет данных."""
    by_id = quota.get("byAccountId") if isinstance(quota.get("byAccountId"), dict) else {}
    by_email = quota.get("byEmail") if isinstance(quota.get("byEmail"), dict) else {}
    entry = None
    aid = str(account_id or "")
    em = str(email or "").strip().lower()
    if aid and isinstance(by_id.get(aid), dict):
        entry = by_id[aid]
    elif em and isinstance(by_email.get(em), dict):
        entry = by_email[em]
    if not isinstance(entry, dict):
        return None
    values = []
    for window in ("primary", "secondary"):
        w = entry.get(window)
        if isinstance(w, dict):
            v = w.get("usedPercent")
            if isinstance(v, (int, float)):
                values.append(float(v))
    return max(values) if values else None


def maybe_switch_for_limit(pool, auth, state, current_email):
    """Переключить аккаунт приложения до полного исчерпания лимита.

    Если у текущего аккаунта использование >= SWITCH_AT_PERCENT (по умолчанию
    98 — остаётся 1-2% запаса), auth.json переводится на следующий рабочий
    аккаунт пула, приложение перезапускается. True — переключение сделано.
    """
    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    account_id = str(tokens.get("account_id") or "")
    refresh_quota_via_cli()
    quota = load_quota()
    used = current_usage_percent(quota, account_id, current_email)
    if used is None or used < SWITCH_AT_PERCENT:
        return False
    log(
        f"лимит {mask_email(current_email)} занят на {used:.0f}% "
        f"(порог {SWITCH_AT_PERCENT}%) — переключаю аккаунт приложения с запасом"
    )
    candidates = select_candidates(pool, auth, quota)
    chosen = None
    for acc in candidates:
        result = probe_token(
            acc.get("accessToken"),
            acc.get("accountId"),
            email=acc.get("email"),
        )
        if result == "valid":
            chosen = acc
            break
        if result == "invalid":
            log(f"кандидат отклонён: {mask_email(acc.get('email'))}")
        else:
            log(f"кандидат unknown (пропущен): {mask_email(acc.get('email'))}")
    if chosen is None:
        log_throttled(
            "limit_switch_no_candidate",
            f"все кандидаты для замены {mask_email(current_email)} недоступны или невалидны",
        )
        return False
    chosen_used = current_usage_percent(
        quota, chosen.get("accountId"), chosen.get("email")
    )
    if chosen_used is not None and chosen_used >= SWITCH_AT_PERCENT:
        log_throttled(
            "limit_switch_all_near",
            "все аккаунты пула почти выжжены — остаюсь на текущем, повторю в следующем цикле",
        )
        return False
    try:
        new_auth = build_auth_from_account(auth, chosen)
        write_auth(AUTH_PATH, new_auth)
    except Exception as exc:
        log(f"ошибка переключения auth.json по лимиту: {type(exc).__name__}")
        return False
    chosen_email = chosen.get("email")
    log(f"переключено на {mask_email(chosen_email)} по лимиту (было {used:.0f}%)")
    now_ts = time.time()
    same_recent = (
        state.get("last_switch_email") == str(chosen_email or "").strip().lower()
        and now_ts - float(state.get("last_switch_notify_ts") or 0) < SUCCESS_NOTIFY_COOLDOWN
    )
    if not same_recent:
        notify_send(
            "Аккаунт Codex обновлён",
            f"У аккаунта закончился лимит — приложение переключено на {mask_email(chosen_email)}",
            urgency="normal",
        )
        state["last_switch_notify_ts"] = int(now_ts)
    state["last_switch_email"] = str(chosen_email or "").strip().lower()
    state["last_switch_at"] = now_iso()
    state["last_status"] = "limit_switched"
    state["last_check_at"] = now_iso()
    restarted = restart_app()
    log(f"перезапуск приложения Codex: {'success' if restarted else 'fail'}")
    save_state(state)
    return True


def run_cycle():
    """Один цикл синхронизации. Возвращает True, если цикл обработан."""
    pool = read_json_file(POOL_PATH)
    auth = read_json_file(AUTH_PATH)
    if pool is None:
        log_throttled("pool_missing", f"не найден или некорректен пул аккаунтов: {POOL_PATH}")
        if auth is None:
            log_throttled("auth_missing", f"не найден или некорректен auth.json: {AUTH_PATH}")
        return False
    if auth is None:
        log_throttled("auth_missing", f"не найден или некорректен auth.json: {AUTH_PATH}")
        return _create_auth_from_pool(pool)

    state = load_state()
    state_changed = False

    # 1. Подтянуть свежие токены того же аккаунта из пула.
    pool_account = find_pool_account(pool, auth)
    synced_from_pool = False
    if pool_account is not None and tokens_differ(pool_account, auth):
        try:
            new_auth = build_auth_from_account(auth, pool_account)
            write_auth(AUTH_PATH, new_auth)
            auth = new_auth
            synced_from_pool = True
            log(
                "токены auth.json обновлены из пула для "
                f"{mask_email(pool_account.get('email'))}"
            )
        except Exception as exc:
            log(f"ошибка записи auth.json из пула: {type(exc).__name__}")
            return True

    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    access_token = tokens.get("access_token")
    account_id = tokens.get("account_id")
    current_email = auth.get("email")
    if not access_token:
        log(f"в auth.json нет access_token ({mask_email(current_email)})")
        return True

    status = probe_token(access_token, account_id, email=current_email)

    if status == "valid":
        if not synced_from_pool and state.get("last_status") not in ("ok", ""):
            log(f"токен снова валиден ({mask_email(current_email)})")
        prev = state.get("last_status")
        state["last_status"] = "ok"
        state["last_ok_at"] = now_iso()
        state["last_check_at"] = now_iso()
        if prev != "ok":
            state_changed = True
            log(f"проверка токена: valid ({mask_email(current_email)})")
        if state_changed:
            save_state(state)
        # Запас по лимиту: переключиться ДО полного исчерпания (1-2%).
        maybe_switch_for_limit(pool, auth, state, current_email)
        return True

    if status == "unknown":
        log(
            f"проверка токена: unknown (сеть/relay/5xx), ничего не меняю "
            f"({mask_email(current_email)})"
        )
        if state.get("last_status") != "unknown":
            state["last_status"] = "unknown"
            state["last_check_at"] = now_iso()
            save_state(state)
        return True

    # status == "invalid"
    log(
        f"токен отклонён (401/403) для {mask_email(current_email)} — "
        "ищу рабочий аккаунт в пуле"
    )
    quota = load_quota()
    candidates = select_candidates(pool, auth, quota)
    chosen = None
    for acc in candidates:
        result = probe_token(
            acc.get("accessToken"),
            acc.get("accountId"),
            email=acc.get("email"),
        )
        if result == "valid":
            chosen = acc
            break
        if result == "invalid":
            log(f"кандидат отклонён: {mask_email(acc.get('email'))}")
        else:
            log(f"кандидат unknown (пропущен): {mask_email(acc.get('email'))}")

    if chosen is None:
        log("рабочий аккаунт в пуле не найден")
        state["last_status"] = "no_valid_account"
        state["last_check_at"] = now_iso()
        state["last_failure_at"] = now_iso()
        now_ts = time.time()
        if now_ts - float(state.get("last_failure_notify_ts") or 0) >= FAILURE_NOTIFY_COOLDOWN:
            notify_send(
                "Не удалось найти рабочий аккаунт",
                "Все аккаунты Codex в пуле недействительны или недоступны",
                urgency="critical",
            )
            state["last_failure_notify_ts"] = int(now_ts)
        save_state(state)
        return True

    try:
        new_auth = build_auth_from_account(auth, chosen)
        write_auth(AUTH_PATH, new_auth)
    except Exception as exc:
        log(f"ошибка переключения auth.json: {type(exc).__name__}")
        return True

    chosen_email = chosen.get("email")
    log(f"переключено на аккаунт {mask_email(chosen_email)}")

    now_ts = time.time()
    same_recent = (
        state.get("last_switch_email") == str(chosen_email or "").strip().lower()
        and now_ts - float(state.get("last_switch_notify_ts") or 0) < SUCCESS_NOTIFY_COOLDOWN
    )
    if not same_recent:
        notify_send(
            "Аккаунт Codex обновлён",
            f"Приложение переключено на рабочий аккаунт {mask_email(chosen_email)}",
            urgency="normal",
        )
        state["last_switch_notify_ts"] = int(now_ts)
    state["last_switch_email"] = str(chosen_email or "").strip().lower()
    state["last_switch_at"] = now_iso()
    state["last_status"] = "switched"
    state["last_check_at"] = now_iso()

    restarted = restart_app()
    if restarted:
        log("перезапуск приложения Codex: success")
    else:
        log("перезапуск приложения Codex: fail")
    save_state(state)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description="Автосинхронизация auth.json Codex с пулом аккаунтов")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--once", action="store_true", help="выполнить один цикл и выйти")
    group.add_argument("--loop", action="store_true", help="работать в бесконечном цикле")
    parser.add_argument("--interval", type=int, default=SLEEP_SECONDS, help="пауза между циклами, сек")
    args = parser.parse_args(argv)

    if args.once:
        ok = run_cycle()
        return 0 if ok else 1

    while True:
        try:
            if not run_cycle():
                time.sleep(max(1, args.interval))
                continue
        except KeyboardInterrupt:
            return 0
        except Exception as exc:
            log(f"неожиданная ошибка цикла: {type(exc).__name__}")
        time.sleep(max(1, args.interval))


if __name__ == "__main__":
    sys.exit(main())
