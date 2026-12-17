#!/usr/bin/env python3
"""Фоновый автосинк auth.json приложения Codex с пулом аккаунтов роутера.

Следит, чтобы ~/.codex/auth.json совпадал с токенами аккаунта в пуле
(openai-codex-accounts.json), проверяет токен через локальный relay и при
401/403 переключает приложение на первый рабочий аккаунт из пула с
наименьшим расходом квоты, после чего перезапускает приложение Codex.

Запуск:
  python3 auth-sync.py --once   # один цикл и выход
  python3 auth-sync.py --loop   # бесконечный цикл (default, sleep 15с)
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

HOME = Path(os.environ.get("HOME") or Path.home())
UID = os.getuid() if hasattr(os, "getuid") else 1000

AUTH_PATH = Path(os.environ.get("AUTH_PATH") or (HOME / ".codex/auth.json"))
POOL_PATH = Path(
    os.environ.get("POOL_PATH")
    or (HOME / ".codex/multi-auth/openai-codex-accounts.json")
)
QUOTA_PATH = Path(
    os.environ.get("QUOTA_PATH")
    or (HOME / ".codex/multi-auth/quota-cache.json")
)
RELAY_URL = os.environ.get("RELAY_URL") or "http://127.0.0.1:17890"
STATE_DIR = Path(
    os.environ.get("STATE_DIR_OVERRIDE") or (HOME / ".local/state/codex-accounts")
)
LOG_FILE = STATE_DIR / "auth-sync.log"
STATE_FILE = STATE_DIR / "auth-sync-state.json"

ME_URL = "https://chatgpt.com/backend-api/me"
USER_AGENT = "Codex/26.1209.41427"
PROBE_TIMEOUT = 8.0
SLEEP_SECONDS = 15
LOG_MAX_BYTES = 1024 * 1024
BACKUP_KEEP = 3
FAILURE_NOTIFY_COOLDOWN = 30 * 60
SUCCESS_NOTIFY_COOLDOWN = 30 * 60
MISSING_LOG_COOLDOWN = 300
_MISSING_LOG_TS = {}
TARGET_MARKERS = (
    "/Codex.app/Contents/MacOS/",
    "/ChatGPT.app/Contents/MacOS/",
    "Codex.app/Contents/MacOS",
    "ChatGPT.app/Contents/MacOS",
)
SKIP_BASENAMES = {
    "python",
    "python3",
    "bash",
    "sh",
    "dash",
    "zsh",
    "fish",
    "osascript",
    "ps",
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
    env.setdefault(
        "PATH",
        f"{HOME / '.local/node/bin'}:{HOME / '.local/npm/bin'}:{HOME / '.local/bin'}:"
        "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    )
    return env


def notify_send(title, body, urgency="normal"):
    """Показать уведомление macOS через osascript. Никогда не бросает исключений."""
    env = build_gui_env()
    osascript = shutil.which("osascript") or (
        "/usr/bin/osascript" if os.path.exists("/usr/bin/osascript") else None
    )
    if not osascript:
        return False
    script = (
        "on run argv\n"
        "display notification (item 2 of argv) with title (item 1 of argv)\n"
        "end run"
    )
    try:
        proc = subprocess.run(
            [osascript, "-e", script, str(title), str(body)],
            env=env,
            capture_output=True,
            text=True,
            timeout=8,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _proc_snapshot():
    """Найти процессы приложения Codex/ChatGPT на macOS через ps."""
    me = os.getpid()
    procs = []
    try:
        proc = subprocess.run(
            ["ps", "-axo", "uid=,pid=,command="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return procs
    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            uid_val = int(parts[0])
            pid = int(parts[1])
        except ValueError:
            continue
        if uid_val != UID or pid == me:
            continue
        cmdline = parts[2].strip()
        if not cmdline:
            continue
        first = cmdline.split(None, 1)[0]
        base = os.path.basename(first)
        if base in SKIP_BASENAMES or base.startswith("python"):
            continue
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


def _app_bundle_candidates():
    candidates = []
    override = os.environ.get("CODEX_MAC_APP")
    if override:
        candidates.append(Path(override).expanduser())
    candidates.extend(
        [
            HOME / "Applications" / "Codex.app",
            Path("/Applications/Codex.app"),
            HOME / "Applications" / "ChatGPT.app",
            Path("/Applications/ChatGPT.app"),
        ]
    )
    seen = set()
    result = []
    for path in candidates:
        key = str(path)
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def restart_app():
    """Перезапустить приложение Codex/ChatGPT на macOS. Возвращает True при успехе."""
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

    opener = shutil.which("open") or ("/usr/bin/open" if os.path.exists("/usr/bin/open") else None)
    if not opener:
        log("restart: команда open не найдена")
        return False

    env = build_gui_env()
    env["HOME"] = str(HOME)
    app_targets = []
    for bundle in _app_bundle_candidates():
        if bundle.exists():
            app_targets.append(str(bundle))
            break
    if not app_targets:
        # open -a попробует найти приложение по имени в стандартных местах.
        app_targets = ["Codex", "ChatGPT"]

    launched = False
    for target in app_targets:
        try:
            proc = subprocess.run(
                [opener, "-a", target],
                env=env,
                cwd=str(HOME),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
                check=False,
            )
            if proc.returncode == 0:
                launched = True
                break
        except Exception:
            continue
    if not launched:
        log("restart: не удалось открыть Codex/ChatGPT (open -a)")
        return False

    deadline = time.time() + 8.0
    while time.time() < deadline:
        if find_app_processes():
            return True
        time.sleep(0.25)
    return False


# --------------------------------------------------------------------------
# Проверка токена
# --------------------------------------------------------------------------

def probe_token(access_token, account_id, timeout=PROBE_TIMEOUT):
    """Вернуть 'valid' (2xx), 'invalid' (401/403) или 'unknown'."""
    if not access_token:
        return "invalid"
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": RELAY_URL, "https": RELAY_URL})
    )
    headers = {
        "Authorization": f"Bearer {access_token}",
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if account_id:
        headers["ChatGPT-Account-ID"] = str(account_id)
    req = urllib.request.Request(ME_URL, headers=headers, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            code = getattr(resp, "status", None) or resp.getcode()
            if 200 <= int(code) < 300:
                return "valid"
            return "unknown"
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return "invalid"
        if 500 <= exc.code < 600:
            return "unknown"
        return "unknown"
    except Exception:
        return "unknown"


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
        result = probe_token(acc.get("accessToken"), acc.get("accountId"))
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

    status = probe_token(access_token, account_id)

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
        result = probe_token(acc.get("accessToken"), acc.get("accountId"))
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
