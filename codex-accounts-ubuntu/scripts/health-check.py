#!/usr/bin/env python3
"""Проверка работоспособности Codex Accounts (только stdlib).

CLI:
  python3 health-check.py --json            # проверить, вывести JSON статуса
  python3 health-check.py --repair --json   # починить и вывести JSON ремонта
"""

import argparse
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HOME = Path(os.environ.get("HOME") or Path.home())
UID = os.getuid() if hasattr(os, "getuid") else 1000
SCRIPTS_DIR = Path(__file__).resolve().parent

RELAY_HOST = "127.0.0.1"
RELAY_PORT = 17890
ROUTER_HOST = "127.0.0.1"
ROUTER_PORT = 45857

OLD_BIN = HOME / ".local/opt/chatgpt-26.1209.41427/usr/lib/chatgpt/ChatGPT"
OLD_META = HOME / ".local/opt/chatgpt-26.1209.41427/usr/lib/chatgpt/resources/linux-package-metadata.json"
NEW_BIN = Path("/usr/lib/chatgpt/ChatGPT")
NEW_META = Path("/usr/lib/chatgpt/resources/linux-package-metadata.json")
FALLBACK_VERSIONS = {"old": "26.1209.41427", "new": "26.1212.32238"}

VERSION_STATE_FILE = HOME / ".config/codex-accounts/codex-app-version"
ENV_FILE = HOME / ".config/codex-multi-auth/env"
STATUS_FILE = HOME / ".local/state/codex-multi-auth/app-bind/runtime-rotation-app-bind-status.json"
ACCOUNTS_STORE = HOME / ".codex/multi-auth/openai-codex-accounts.json"
QUOTA_CACHE = HOME / ".codex/multi-auth/quota-cache.json"
WRAPPER = HOME / ".local/bin/chatgpt"

RELAY_UNIT = "codex-proxy-relay.service"
ROUTER_UNIT = "codex-multi-auth-router.service"
BANNER_UNIT = "banner-watchdog.service"
MONITOR_UNIT = "codex-monitor.service"

SERVICE_ITEM_UNITS = [RELAY_UNIT, ROUTER_UNIT, BANNER_UNIT, MONITOR_UNIT]


def _short(value, limit=160):
    text = str(value or "").replace("\n", " ").replace("\r", " ").strip()
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _fmt_bytes(num):
    try:
        n = float(num)
    except Exception:
        return "0 Б"
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024 or unit == "ГБ":
            if unit == "Б":
                return f"{int(n)} {unit}"
            return f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} ГБ"


# ---------------------------------------------------------------- окружение


def _display_value():
    disp = (os.environ.get("DISPLAY") or "").strip()
    if disp:
        return disp
    for num in ("1", "0"):
        if os.path.exists(f"/tmp/.X11-unix/X{num}"):
            return f":{num}"
    return ":1"


def _base_user_env():
    env = os.environ.copy()
    env["HOME"] = str(HOME)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{UID}")
    if not env.get("DBUS_SESSION_BUS_ADDRESS"):
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{UID}/bus"
    path = env.get("PATH") or "/usr/local/bin:/usr/bin:/bin"
    local_bin = str(HOME / ".local/bin")
    if local_bin not in path.split(":"):
        path = local_bin + ":" + path
    env["PATH"] = path
    return env


def build_gui_env():
    env = _base_user_env()
    env["DISPLAY"] = _display_value()
    return env


def _systemctl(*args, timeout=4):
    env = _base_user_env()
    try:
        proc = subprocess.run(
            ["systemctl", "--user", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except Exception as exc:
        return 127, "", _short(exc)


def _systemd_available(timeout=3.0):
    """Один раз проверить, доступен ли пользовательский systemd."""
    try:
        rc, out, err = _systemctl("show-environment", timeout=timeout)
    except Exception:
        return False
    if rc == 0:
        return True
    text = f"{err} {out}".lower()
    if rc == 127 or any(
        marker in text
        for marker in (
            "failed to connect to bus",
            "connection refused",
            "no medium found",
            "no such file",
            "timed out",
        )
    ):
        return False
    # Например, degraded-состояние: is-system-running возвращает 1, но systemd жив.
    try:
        rc2, out2, _err2 = _systemctl("is-system-running", timeout=timeout)
    except Exception:
        return False
    state = out2.splitlines()[0].strip().lower() if out2 else ""
    return state in ("running", "degraded", "starting", "maintenance", "initializing", "stopping")


def _is_active(unit):
    _rc, out, _err = _systemctl("is-active", unit, timeout=3)
    state = out.splitlines()[0].strip() if out else "unknown"
    return (state == "active"), state


def _list_unit_files():
    rc, out, _err = _systemctl("list-unit-files", "--no-legend", "--no-pager", timeout=4)
    if rc != 0:
        return None
    units = set()
    for line in out.splitlines():
        parts = line.split()
        if parts:
            units.add(parts[0])
    return units


def _any_process_cmdline_contains(needle):
    """Есть ли процесс (не наш) с указанной подстрокой в командной строке."""
    self_pid = os.getpid()
    try:
        entries = os.listdir("/proc")
    except Exception:
        return False
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == self_pid:
            continue
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            if not raw:
                continue
            text = raw.replace(b"\0", b" ").decode("utf-8", "replace")
            if needle in text:
                return True
        except Exception:
            continue
    return False


def _tcp_open(host, port, timeout=2.0):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------- версии


def _read_metadata_version(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            ver = data.get("version")
            if isinstance(ver, str) and ver.strip():
                return ver.strip()
    except Exception:
        pass
    return None


def _read_current_version_id():
    try:
        if VERSION_STATE_FILE.exists():
            txt = VERSION_STATE_FILE.read_text(encoding="utf-8", errors="replace").strip()
            if txt == "new":
                return "new"
    except Exception:
        pass
    return "old"


def build_version_block():
    current = _read_current_version_id()
    versions = []
    for vid in ("old", "new"):
        binp = OLD_BIN if vid == "old" else NEW_BIN
        meta = OLD_META if vid == "old" else NEW_META
        meta_ver = _read_metadata_version(meta)
        ver = meta_ver or FALLBACK_VERSIONS[vid]
        available = bool(
            binp.is_file()
            and os.access(str(binp), os.X_OK)
            and meta_ver is not None
        )
        label = f"{'Рабочая' if vid == 'old' else 'Новая'} {ver}"
        versions.append(
            {
                "id": vid,
                "label": label,
                "version": ver,
                "active": vid == current,
                "available": available,
            }
        )
    current_version = next(
        (v["version"] for v in versions if v["id"] == current),
        FALLBACK_VERSIONS.get(current, ""),
    )
    return {
        "current": current,
        "current_version": current_version,
        "versions": versions,
    }


# ---------------------------------------------------------------- процессы


def _old_prefix():
    return str(HOME / ".local/opt/chatgpt-")


def _is_codex_main_argv0(argv0):
    if "/ChatGPT" not in argv0:
        return False
    return argv0.startswith(_old_prefix()) or argv0.startswith("/usr/lib/chatgpt/ChatGPT")


def _exe_from_argv0(argv0):
    # Electron может перезаписать cmdline одной строкой «путь аргументы».
    return argv0.split(" ", 1)[0]


def find_app_processes():
    """Главные процессы приложения Codex (без --type=), список (pid, exe, full_cmdline)."""
    result = []
    self_pid = os.getpid()
    try:
        entries = os.listdir("/proc")
    except Exception:
        return result
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == self_pid:
            continue
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            if not raw:
                continue
            parts = [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]
            if not parts:
                continue
            argv0 = parts[0]
            full = " ".join(parts)
            exe = _exe_from_argv0(argv0)
            if not _is_codex_main_argv0(exe):
                continue
            if "--type=" in full:
                continue
            result.append((pid, exe, full))
        except Exception:
            continue
    return result


# ---------------------------------------------------------------- проверки


def check_relay(systemd_ok=None):
    if systemd_ok is None:
        systemd_ok = _systemd_available()
    tcp_ok = _tcp_open(RELAY_HOST, RELAY_PORT, timeout=2.0)
    if not systemd_ok:
        # Без systemd судим только по TCP-порту.
        if tcp_ok:
            return {
                "id": "relay",
                "title": "Прокси",
                "ok": True,
                "level": "ok",
                "detail": f"порт {RELAY_PORT} слушает (systemd недоступен, состояние службы неизвестно)",
            }
        return {
            "id": "relay",
            "title": "Прокси",
            "ok": False,
            "level": "fail",
            "detail": f"порт {RELAY_PORT} не отвечает (systemd недоступен)",
        }
    svc_ok, state = _is_active(RELAY_UNIT)
    ok = tcp_ok and svc_ok
    if ok:
        detail = f"порт {RELAY_PORT} слушает, служба active"
        level = "ok"
    else:
        problems = []
        if not tcp_ok:
            problems.append(f"порт {RELAY_PORT} не отвечает")
        if not svc_ok:
            problems.append(f"служба {RELAY_UNIT}: {state or 'inactive'}")
        detail = "; ".join(problems)
        level = "fail"
    return {"id": "relay", "title": "Прокси", "ok": ok, "level": level, "detail": detail}


def check_internet():
    proxy = f"http://{RELAY_HOST}:{RELAY_PORT}"
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    )
    req = urllib.request.Request(
        "https://chatgpt.com/backend-api/codex/models",
        headers={"User-Agent": "codex-health-check/1.0"},
        method="GET",
    )
    try:
        resp = opener.open(req, timeout=8)
        code = resp.getcode()
        try:
            resp.read(256)
        except Exception:
            pass
        try:
            resp.close()
        except Exception:
            pass
        return {
            "id": "internet",
            "title": "Интернет",
            "ok": True,
            "level": "ok",
            "detail": f"HTTP {code}, связь через прокси есть",
        }
    except urllib.error.HTTPError as exc:
        code = getattr(exc, "code", "?")
        try:
            exc.close()
        except Exception:
            pass
        return {
            "id": "internet",
            "title": "Интернет",
            "ok": True,
            "level": "ok",
            "detail": f"HTTP {code}, связь через прокси есть",
        }
    except Exception as exc:
        reason = getattr(exc, "reason", exc)
        reason_txt = _short(reason, 120) or type(exc).__name__
        if "timed out" in reason_txt.lower() or "timeout" in reason_txt.lower():
            reason_txt = "таймаут 8 с"
        return {
            "id": "internet",
            "title": "Интернет",
            "ok": False,
            "level": "fail",
            "detail": f"нет связи через прокси: {reason_txt}",
        }


def check_router():
    tcp_ok = _tcp_open(ROUTER_HOST, ROUTER_PORT, timeout=2.0)
    state = None
    pid = None
    pid_alive = False
    file_error = None
    try:
        data = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            state = data.get("state")
            raw_pid = data.get("pid")
            if isinstance(raw_pid, int) or (isinstance(raw_pid, str) and raw_pid.isdigit()):
                pid = int(raw_pid)
                try:
                    os.kill(pid, 0)
                    pid_alive = Path(f"/proc/{pid}").exists()
                except Exception:
                    pid_alive = False
        else:
            file_error = "status-файл не объект JSON"
    except FileNotFoundError:
        file_error = "status-файл не найден"
    except Exception as exc:
        file_error = f"status-файл не читается ({_short(exc, 80)})"

    ok = tcp_ok and state == "running" and pid_alive
    if ok:
        return {
            "id": "router",
            "title": "Роутер аккаунтов",
            "ok": True,
            "level": "ok",
            "detail": f"порт {ROUTER_PORT} слушает, state=running, pid {pid}",
        }
    problems = []
    if not tcp_ok:
        problems.append(f"порт {ROUTER_PORT} не отвечает")
    if file_error:
        problems.append(file_error)
    else:
        if state != "running":
            problems.append(f"state={state!r}")
        if not pid_alive:
            problems.append(f"процесс pid {pid} не жив" if pid else "pid не указан")
    return {
        "id": "router",
        "title": "Роутер аккаунтов",
        "ok": False,
        "level": "fail",
        "detail": "; ".join(problems) or "роутер не работает",
    }


def _check_services_without_systemd():
    relay_port = _tcp_open(RELAY_HOST, RELAY_PORT, timeout=1.5)
    router_port = _tcp_open(ROUTER_HOST, ROUTER_PORT, timeout=1.5)
    banner_proc = _any_process_cmdline_contains("banner-watchdog")
    monitor_proc = _any_process_cmdline_contains("monitor-notify.py")

    parts = [
        "systemd недоступен",
        f"порт {RELAY_PORT}: {'слушает' if relay_port else 'не отвечает'}",
        f"порт {ROUTER_PORT}: {'слушает' if router_port else 'не отвечает'}",
        f"banner-watchdog: {'процесс найден' if banner_proc else 'процесс не найден'}",
        f"монитор: {'процесс найден' if monitor_proc else 'процесс не найден'}",
    ]
    missing_core = []
    if not relay_port:
        missing_core.append("прокси")
    if not router_port:
        missing_core.append("роутер аккаунтов")
    if missing_core:
        return {
            "id": "services",
            "title": "Службы",
            "ok": False,
            "level": "fail",
            "detail": "; ".join(parts) + "; не работают: " + ", ".join(missing_core),
        }
    return {
        "id": "services",
        "title": "Службы",
        "ok": True,
        "level": "warn",
        "detail": "; ".join(parts),
    }


def check_services(systemd_ok=None):
    if systemd_ok is None:
        systemd_ok = _systemd_available()
    if not systemd_ok:
        return _check_services_without_systemd()
    units = _list_unit_files()
    failed = []
    active_names = []
    warn_missing = []

    def inspect(unit, required, missing_warn):
        if units is not None and unit not in units:
            if required:
                failed.append(f"{unit} не установлена")
            elif missing_warn:
                warn_missing.append(unit)
            return
        if units is None and not required:
            # Не смогли получить список служб — опциональные проверяем только если active.
            ok, state = _is_active(unit)
            if ok:
                active_names.append(unit)
            return
        if units is None and required:
            ok, state = _is_active(unit)
            if ok:
                active_names.append(unit)
            else:
                failed.append(f"{unit} ({state})")
            return
        ok, state = _is_active(unit)
        if ok:
            active_names.append(unit)
        else:
            failed.append(f"{unit} ({state})")

    inspect(RELAY_UNIT, required=True, missing_warn=False)
    inspect(ROUTER_UNIT, required=True, missing_warn=False)
    inspect(BANNER_UNIT, required=False, missing_warn=True)
    inspect(MONITOR_UNIT, required=False, missing_warn=False)

    if failed:
        level = "fail"
        ok = False
        detail = "не работают: " + ", ".join(failed)
        if active_names:
            detail += "; работают: " + ", ".join(active_names)
    elif warn_missing:
        level = "warn"
        ok = True
        detail = ", ".join(warn_missing) + " не установлена; работают: " + ", ".join(active_names)
    else:
        level = "ok"
        ok = True
        detail = "все службы работают: " + ", ".join(active_names)
    return {"id": "services", "title": "Службы", "ok": ok, "level": level, "detail": detail}


def check_app(version_block=None):
    procs = find_app_processes()
    if procs:
        versions = []
        old_str = str(OLD_BIN)
        new_str = str(NEW_BIN)
        for _pid, exe, _full in procs:
            if exe == old_str:
                label = f"{FALLBACK_VERSIONS['old']} (рабочая)"
            elif exe == new_str:
                label = f"{FALLBACK_VERSIONS['new']} (новая)"
            else:
                label = exe
            if label not in versions:
                versions.append(label)
        detail = "запущено: " + ", ".join(versions) if versions else f"запущено (процессов: {len(procs)})"
        return {
            "id": "app",
            "title": "Приложение Codex",
            "ok": True,
            "level": "ok",
            "detail": detail,
        }
    return {
        "id": "app",
        "title": "Приложение Codex",
        "ok": False,
        "level": "fail",
        "detail": "приложение не запущено",
    }


def check_version(version_block):
    current = version_block["current"]
    cur_ver = version_block["current_version"]
    entry = next((v for v in version_block["versions"] if v["id"] == current), None)
    word = "рабочая" if current == "old" else "новая"
    available = bool(entry and entry.get("available"))
    detail = f"{cur_ver} ({word})"
    if not available:
        detail += ", файл приложения или метаданные недоступны"
        return {
            "id": "version",
            "title": "Версия Codex",
            "ok": False,
            "level": "fail",
            "detail": detail,
        }
    return {"id": "version", "title": "Версия Codex", "ok": True, "level": "ok", "detail": detail}


def _parse_env_dir_values(text):
    values = []
    pattern = re.compile(r"^\s*(?:export\s+)?CODEX_MULTI_AUTH_DIR\s*=\s*(.*)$")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = pattern.match(line)
        if match:
            val = match.group(1).strip()
            if len(val) >= 2 and val[0] in ("'", '"') and val[-1] == val[0]:
                val = val[1:-1]
            values.append(val)
    return values


def check_storage():
    problems = []
    warnings = []

    store = ACCOUNTS_STORE
    if not os.path.lexists(store):
        problems.append(f"файл данных не найден: {store}")
    elif os.path.islink(store):
        try:
            target = os.readlink(store)
        except Exception:
            target = "?"
        problems.append(f"файл данных — символическая ссылка на {target}")
    else:
        try:
            st = os.lstat(store)
            if not stat.S_ISREG(st.st_mode):
                problems.append("файл данных не является обычным файлом")
        except Exception as exc:
            problems.append(f"файл данных недоступен: {_short(exc, 80)}")
        try:
            real = os.path.realpath(store)
            if real.startswith("/mnt/windows") or str(store).startswith("/mnt/windows"):
                problems.append(f"данные указывают на /mnt/windows ({real})")
        except Exception:
            pass

    if ENV_FILE.exists():
        try:
            text = ENV_FILE.read_text(encoding="utf-8", errors="replace")
            for val in _parse_env_dir_values(text):
                if val.startswith("/mnt/windows"):
                    problems.append(f"env указывает CODEX_MULTI_AUTH_DIR на {val}")
                    break
        except Exception as exc:
            warnings.append(f"env-файл не читается: {_short(exc, 80)}")
    else:
        warnings.append("env-файл не найден")

    if problems:
        return {
            "id": "storage",
            "title": "Данные аккаунтов",
            "ok": False,
            "level": "fail",
            "detail": "; ".join(problems) + ("; " + "; ".join(warnings) if warnings else ""),
        }
    if warnings:
        return {
            "id": "storage",
            "title": "Данные аккаунтов",
            "ok": True,
            "level": "warn",
            "detail": "; ".join(warnings),
        }
    return {
        "id": "storage",
        "title": "Данные аккаунтов",
        "ok": True,
        "level": "ok",
        "detail": "данные хранятся локально, env в порядке",
    }


def check_limits(now_ms=None):
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    updated_at_ms = None
    age_min = None
    stale = True
    all_exhausted = False
    accounts = 0

    try:
        raw_text = QUOTA_CACHE.read_text(encoding="utf-8")
        data = json.loads(raw_text)
        if not isinstance(data, dict):
            raise ValueError("не объект JSON")
    except FileNotFoundError:
        quota = {
            "updated_at_ms": None,
            "age_min": None,
            "stale": True,
            "all_exhausted": False,
            "accounts": 0,
        }
        return (
            {
                "id": "limits",
                "title": "Лимиты",
                "ok": False,
                "level": "fail",
                "detail": "quota-cache.json не найден, аккаунтов: 0",
            },
            quota,
        )
    except Exception as exc:
        quota = {
            "updated_at_ms": None,
            "age_min": None,
            "stale": True,
            "all_exhausted": False,
            "accounts": 0,
        }
        return (
            {
                "id": "limits",
                "title": "Лимиты",
                "ok": False,
                "level": "fail",
                "detail": f"quota-cache.json не читается ({_short(exc, 80)}), аккаунтов: 0",
            },
            quota,
        )

    by = data.get("byAccountId")
    if not isinstance(by, dict) or not by:
        by_email = data.get("byEmail")
        if isinstance(by_email, dict):
            by = by_email
        else:
            by = {}

    items = list(by.values()) if isinstance(by, dict) else []
    accounts = len(items)
    updated_values = []
    exhausted_flags = []

    def _ge100(value):
        return isinstance(value, (int, float)) and value >= 100

    for acc in items:
        if not isinstance(acc, dict):
            exhausted_flags.append(False)
            continue
        ua = acc.get("updatedAt")
        if isinstance(ua, (int, float)):
            updated_values.append(int(ua))
        primary = acc.get("primary") if isinstance(acc.get("primary"), dict) else {}
        secondary = acc.get("secondary") if isinstance(acc.get("secondary"), dict) else {}
        exhausted_flags.append(
            _ge100(primary.get("usedPercent")) or _ge100(secondary.get("usedPercent"))
        )

    if updated_values:
        updated_at_ms = max(updated_values)
    else:
        try:
            updated_at_ms = int(QUOTA_CACHE.stat().st_mtime * 1000)
        except Exception:
            updated_at_ms = now_ms

    age_min = round(max(0.0, (now_ms - updated_at_ms) / 60000.0), 1)
    stale = age_min > 30
    all_exhausted = bool(accounts > 0 and all(exhausted_flags))

    detail = f"обновлено {int(round(age_min))} мин назад, аккаунтов: {accounts}"
    if accounts == 0:
        level = "fail"
        detail = "нет аккаунтов в кэше квоты, аккаунтов: 0"
    elif all_exhausted:
        level = "fail"
        detail += ", лимиты исчерпаны на всех аккаунтах"
    elif stale:
        level = "warn"
        detail += ", данные устарели"
    else:
        level = "ok"
    item = {
        "id": "limits",
        "title": "Лимиты",
        "ok": level != "fail",
        "level": level,
        "detail": detail,
    }
    quota = {
        "updated_at_ms": updated_at_ms,
        "age_min": age_min,
        "stale": stale,
        "all_exhausted": all_exhausted,
        "accounts": accounts,
    }
    return item, quota


def check_disk():
    try:
        free = shutil.disk_usage("/").free
    except Exception as exc:
        return {
            "id": "disk",
            "title": "Место на диске",
            "ok": False,
            "level": "fail",
            "detail": f"не удалось проверить диск: {_short(exc, 80)}",
        }
    gb = free / 1_000_000_000.0
    detail = f"{gb:.1f} ГБ свободно"
    if free < 200 * 1_000_000:
        level = "fail"
    elif free < 1_500_000_000:
        level = "warn"
    else:
        level = "ok"
    return {
        "id": "disk",
        "title": "Место на диске",
        "ok": level != "fail",
        "level": level,
        "detail": detail,
    }


def _safe_check(func, item_id, title, *args):
    try:
        return func(*args)
    except Exception as exc:
        return {
            "id": item_id,
            "title": title,
            "ok": False,
            "level": "fail",
            "detail": f"ошибка проверки: {_short(exc, 120)}",
        }


def collect_status():
    now_ms = int(time.time() * 1000)
    version_block = build_version_block()
    try:
        systemd_ok = _systemd_available()
    except Exception:
        systemd_ok = False
    items = [
        _safe_check(check_relay, "relay", "Прокси", systemd_ok),
        _safe_check(check_internet, "internet", "Интернет"),
        _safe_check(check_router, "router", "Роутер аккаунтов"),
        _safe_check(check_services, "services", "Службы", systemd_ok),
        _safe_check(check_app, "app", "Приложение Codex", version_block),
        _safe_check(check_version, "version", "Версия Codex", version_block),
        _safe_check(check_storage, "storage", "Данные аккаунтов"),
    ]
    limits_item, quota = _safe_check_limits(now_ms)
    items.append(limits_item)
    items.append(_safe_check(check_disk, "disk", "Место на диске"))

    failed = [it["title"] for it in items if not it.get("ok")]
    warns = [it["title"] for it in items if it.get("ok") and it.get("level") == "warn"]
    ok = not failed
    if failed:
        summary = "Есть проблемы: " + ", ".join(failed)
        if warns:
            summary += ". Предупреждения: " + ", ".join(warns)
    elif warns:
        summary = "Работает, есть предупреждения: " + ", ".join(warns)
    else:
        summary = "Всё работает"

    return {
        "checked_at_ms": now_ms,
        "ok": ok,
        "summary": summary,
        "items": items,
        "version": version_block,
        "quota": quota,
    }


def _safe_check_limits(now_ms):
    try:
        return check_limits(now_ms)
    except Exception as exc:
        item = {
            "id": "limits",
            "title": "Лимиты",
            "ok": False,
            "level": "fail",
            "detail": f"ошибка проверки: {_short(exc, 120)}",
        }
        quota = {
            "updated_at_ms": None,
            "age_min": None,
            "stale": True,
            "all_exhausted": False,
            "accounts": 0,
        }
        return item, quota


# ---------------------------------------------------------------- ремонт


def _load_local_module(module_name, filename):
    import importlib.util

    path = SCRIPTS_DIR / filename
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"не найден модуль {filename}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _atomic_write_bytes(target, data, mode=0o600):
    target = Path(target)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.tmp-", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, mode)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
        try:
            os.chmod(target, mode)
        except OSError:
            pass
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass


def _repair_service(unit, required, steps, use_start=False):
    def add(ok, text):
        steps.append({"ok": bool(ok), "text": text})

    try:
        ok_now, _state = _is_active(unit)
        if ok_now:
            return
        action = "start" if use_start else "restart"
        rc, out, err = _systemctl(action, unit, timeout=5)
        time.sleep(1.0)
        ok_after, state_after = _is_active(unit)
        if not ok_after and action == "restart" and rc != 0:
            rc2, out2, err2 = _systemctl("start", unit, timeout=5)
            time.sleep(1.0)
            ok_after, state_after = _is_active(unit)
            if rc2 == 0:
                rc, out, err = rc2, out2, err2
        if ok_after:
            add(True, f"Служба {unit} запущена" if use_start else f"Служба {unit} перезапущена")
        else:
            err_txt = _short(err or out, 100)
            suffix = f" ({err_txt})" if err_txt and err_txt != "unknown" else ""
            add(False, f"Служба {unit} не запустилась: {state_after}{suffix}")
    except Exception as exc:
        add(False, f"Служба {unit}: ошибка ({_short(exc, 100)})")


def _repair_storage(steps):
    def add(ok, text):
        steps.append({"ok": bool(ok), "text": text})

    store = ACCOUNTS_STORE
    try:
        if os.path.islink(store):
            try:
                data = store.read_bytes()
                if not data:
                    raise ValueError("файл по ссылке пустой")
                _atomic_write_bytes(store, data, mode=0o600)
                if os.path.islink(store) or not store.is_file():
                    raise RuntimeError("ссылка не заменена обычным файлом")
                add(True, "Данные аккаунтов перенесены в локальный файл (вместо ссылки)")
            except Exception as exc:
                add(False, f"Не удалось заменить ссылку данных аккаунтов: {_short(exc, 120)}")
    except Exception as exc:
        add(False, f"Проверка ссылки данных аккаунтов: ошибка ({_short(exc, 100)})")

    try:
        if ENV_FILE.exists() and not ENV_FILE.is_symlink():
            text = ENV_FILE.read_text(encoding="utf-8", errors="replace")
            pattern = re.compile(r"^(\s*(?:export\s+)?CODEX_MULTI_AUTH_DIR\s*=\s*)(.*)$")
            changed = False
            new_lines = []
            for line in text.splitlines(keepends=True):
                body = line.rstrip("\r\n")
                ending = line[len(body):]
                match = pattern.match(body)
                if match:
                    raw_val = match.group(2).strip()
                    val = raw_val
                    if len(val) >= 2 and val[0] in ("'", '"') and val[-1] == val[0]:
                        val = val[1:-1]
                    if val.startswith("/mnt/windows"):
                        new_lines.append(
                            f'CODEX_MULTI_AUTH_DIR="{HOME}/.codex/multi-auth"' + (ending or "\n")
                        )
                        changed = True
                        continue
                new_lines.append(line)
            if changed:
                new_text = "".join(new_lines)
                _atomic_write_bytes(
                    ENV_FILE, new_text.encode("utf-8"), mode=0o600
                )
                add(True, "Исправлен путь CODEX_MULTI_AUTH_DIR в env-файле")
    except Exception as exc:
        add(False, f"Не удалось исправить env-файл: {_short(exc, 120)}")


def _repair_permissions(steps):
    changed = []
    failed = []
    candidates = [
        SCRIPTS_DIR / "accounts.txt",
        SCRIPTS_DIR / "proxy.json",
        SCRIPTS_DIR / "proxies.json",
        SCRIPTS_DIR / "5sim.json",
        SCRIPTS_DIR / "gmail.json",
        HOME / ".codex/auth.json",
        ACCOUNTS_STORE,
    ]
    for path in candidates:
        try:
            if os.path.islink(path) or not path.is_file():
                continue
            mode = stat.S_IMODE(os.stat(path).st_mode)
            if mode & ~0o600:
                os.chmod(path, 0o600)
                changed.append(path.name)
        except Exception as exc:
            failed.append(f"{path.name}: {_short(exc, 80)}")
    if changed:
        steps.append(
            {
                "ok": True,
                "text": "Права 600 выставлены: " + ", ".join(changed),
            }
        )
    if failed:
        steps.append(
            {
                "ok": False,
                "text": "Не удалось выставить права: " + "; ".join(failed),
            }
        )


def launch_app(wait_seconds=6.0, expect_bin=None):
    """Запустить приложение через обёртку. Возвращает (ok, text)."""
    if not WRAPPER.is_file():
        return False, f"не найден запускатор {WRAPPER}"
    if not os.access(str(WRAPPER), os.X_OK):
        return False, f"запускатор {WRAPPER} не исполняемый"
    env = build_gui_env()
    try:
        proc = subprocess.Popen(
            [str(WRAPPER)],
            env=env,
            cwd=str(HOME),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except Exception as exc:
        return False, f"не удалось запустить приложение: {_short(exc, 120)}"

    deadline = time.time() + wait_seconds
    expect_str = str(expect_bin) if expect_bin else None
    while time.time() < deadline:
        time.sleep(0.3)
        procs = find_app_processes()
        if expect_str:
            matched = [p for p in procs if p[1] == expect_str]
        else:
            matched = procs
        if matched:
            return True, "приложение запущено"
        rc = proc.poll()
        if rc is not None:
            # Успел появиться и тут же завершиться?
            procs = find_app_processes()
            if (not expect_str and procs) or (expect_str and any(p[1] == expect_str for p in procs)):
                return True, "приложение запущено"
            return False, f"приложение завершилось при запуске (код {rc})"
    return False, f"приложение не появилось за {int(wait_seconds)} с"


def repair():
    steps = []

    def add(ok, text):
        steps.append({"ok": bool(ok), "text": text})

    # 1. Службы relay/router/banner + codex-monitor
    try:
        systemd_ok = _systemd_available()
    except Exception:
        systemd_ok = False

    if not systemd_ok:
        relay_up = _tcp_open(RELAY_HOST, RELAY_PORT, timeout=1.5)
        router_up = _tcp_open(ROUTER_HOST, ROUTER_PORT, timeout=1.5)
        if relay_up and router_up:
            add(
                True,
                "systemd недоступен: прокси и роутер отвечают по портам, перезапуск не требуется",
            )
        else:
            down = []
            if not relay_up:
                down.append(f"порт {RELAY_PORT}")
            if not router_up:
                down.append(f"порт {ROUTER_PORT}")
            add(
                False,
                "systemd недоступен, не удалось перезапустить службы (не отвечают: "
                + ", ".join(down)
                + ")",
            )
    else:
        try:
            units = _list_unit_files()
        except Exception:
            units = None

        for unit in (RELAY_UNIT, ROUTER_UNIT):
            try:
                _repair_service(unit, required=True, steps=steps)
            except Exception as exc:
                add(False, f"Служба {unit}: ошибка ({_short(exc, 100)})")

        try:
            if units is None or BANNER_UNIT in units:
                _repair_service(BANNER_UNIT, required=False, steps=steps)
        except Exception as exc:
            add(False, f"Служба {BANNER_UNIT}: ошибка ({_short(exc, 100)})")

        try:
            if units is not None and MONITOR_UNIT in units:
                _repair_service(MONITOR_UNIT, required=False, steps=steps, use_start=True)
        except Exception as exc:
            add(False, f"Служба {MONITOR_UNIT}: ошибка ({_short(exc, 100)})")

    # 2. Данные аккаунтов и env
    _repair_storage(steps)

    # 3. Права на секреты
    _repair_permissions(steps)

    # 4. Приложение
    try:
        if not find_app_processes():
            ok, text = launch_app(wait_seconds=6.0)
            add(ok, "Приложение Codex запущено" if ok else f"Приложение не запущено: {text}")
    except Exception as exc:
        add(False, f"Запуск приложения: ошибка ({_short(exc, 120)})")

    # 5. Очистка мусора
    try:
        cleanup_mod = _load_local_module("codex_cleanup", "cleanup.py")
        result = cleanup_mod.cleanup(quiet=True)
        freed = int(result.get("freed_bytes", 0) or 0)
        removed = int(result.get("removed_files", 0) or 0)
        add(
            True,
            f"очищено: удалено файлов {removed}, освобождено {_fmt_bytes(freed)}",
        )
    except Exception as exc:
        add(False, f"очистка не выполнена: {_short(exc, 120)}")

    status = collect_status()
    ok_all_steps = all(bool(s.get("ok")) for s in steps)
    failed_steps = [s.get("text", "") for s in steps if not s.get("ok")]
    if failed_steps:
        message = "Ремонт завершён с ошибками: " + "; ".join(failed_steps)
        message += ". " + str(status.get("summary", ""))
    else:
        message = "Ремонт завершён. " + str(status.get("summary", ""))
    return {
        "ok": ok_all_steps,
        "steps": steps,
        "message": message,
        "status": status,
    }


# ---------------------------------------------------------------- CLI


def main(argv=None):
    parser = argparse.ArgumentParser(description="Проверка и ремонт Codex Accounts")
    parser.add_argument("--json", action="store_true", help="вывести JSON")
    parser.add_argument("--repair", action="store_true", help="починить проблемы")
    args = parser.parse_args(argv)

    if args.repair:
        try:
            result = repair()
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            err = {
                "ok": False,
                "steps": [],
                "message": "Ошибка ремонта: " + _short(exc),
                "status": None,
            }
            print(json.dumps(err, ensure_ascii=False, indent=2))
            return 1

    try:
        status = collect_status()
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        err = {
            "checked_at_ms": int(time.time() * 1000),
            "ok": False,
            "summary": "Ошибка проверки: " + _short(exc),
            "items": [],
            "version": {
                "current": "old",
                "current_version": FALLBACK_VERSIONS["old"],
                "versions": [],
            },
            "quota": {
                "updated_at_ms": None,
                "age_min": None,
                "stale": True,
                "all_exhausted": False,
                "accounts": 0,
            },
        }
        print(json.dumps(err, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main())
