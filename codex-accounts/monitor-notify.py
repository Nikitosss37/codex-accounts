#!/usr/bin/env python3
"""Ночной сторож Codex Accounts: проверка, авторемонт и уведомления.

Запускается как фоновая служба (codex-monitor.service), проверяет состояние
раз в 5 минут (300 секунд) через health-check.py (локальные проверки без
внешних API-запросов), сам чинит проблемы relay/router/services/app/storage
(не чаще раза в 5 минут на проблему) и показывает desktop-уведомления
только при появлении новой проблемы (повтор через 6 часов, если держится).
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOME = Path(os.environ.get("HOME") or Path.home())
UID = os.getuid() if hasattr(os, "getuid") else 1000
SCRIPTS_DIR = Path(__file__).resolve().parent
STATE_DIR = HOME / ".local/state/codex-accounts"
STATE_FILE = STATE_DIR / "notify-state.json"

CHECK_INTERVAL = 300
REPEAT_AFTER_MS = 6 * 60 * 60 * 1000
CLEANUP_INTERVAL_MS = 60 * 60 * 1000
REPAIR_RETRY_MS = 5 * 60 * 1000
REPAIR_NOTICE_COOLDOWN_MS = 10 * 60 * 1000
REPAIRABLE_IDS = ("relay", "router", "services", "app", "storage")
LOG_MAX_BYTES = 1024 * 1024


def _short(value, limit=400):
    text = str(value or "").replace("\n", " ").replace("\r", " ").strip()
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def load_local_module(module_name, filename):
    path = SCRIPTS_DIR / filename
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"не найден модуль {filename}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hc = load_local_module("codex_health_check", "health-check.py")


def _notify_env():
    try:
        return hc.build_gui_env()
    except Exception:
        env = os.environ.copy()
        env["HOME"] = str(HOME)
        env.setdefault("DISPLAY", ":1")
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{UID}")
        if not env.get("DBUS_SESSION_BUS_ADDRESS"):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{UID}/bus"
        return env


def notify_send(title, body, urgency="normal"):
    """Показать desktop-уведомление. Никогда не бросает исключений."""
    title = _short(title, 120)
    body = _short(body, 600)
    urgency = "critical" if urgency == "critical" else "normal"
    env = _notify_env()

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

    gdbus_bin = shutil.which("gdbus") or (
        "/usr/bin/gdbus" if os.path.exists("/usr/bin/gdbus") else None
    )
    if gdbus_bin:
        try:
            urgency_byte = 2 if urgency == "critical" else 1
            hints = f"@a{{sv}} {{'urgency': <byte {urgency_byte}>}}"
            proc = subprocess.run(
                [
                    gdbus_bin,
                    "call",
                    "--session",
                    "--dest",
                    "org.freedesktop.Notifications",
                    "--object-path",
                    "/org/freedesktop/Notifications",
                    "--method",
                    "org.freedesktop.Notifications.Notify",
                    "Codex Accounts",
                    "0",
                    "",
                    title,
                    body,
                    "@as []",
                    hints,
                    "8000",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=8,
            )
            return proc.returncode == 0
        except Exception:
            return False
    return False


def _state_default():
    return {
        "notified": {},
        "active": [],
        "last_cleanup_ms": 0,
        "repair_attempts": {},
        "last_repair_notice_ms": 0,
    }


def load_state():
    state = _state_default()
    try:
        data = json.loads(Path(STATE_FILE).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            notified = data.get("notified")
            if isinstance(notified, dict):
                clean = {}
                for key, val in notified.items():
                    if isinstance(key, str) and isinstance(val, (int, float)):
                        clean[key] = int(val)
                state["notified"] = clean
            elif isinstance(notified, list):
                state["notified"] = {
                    key: 0 for key in notified if isinstance(key, str)
                }
            active = data.get("active")
            if isinstance(active, list):
                state["active"] = [key for key in active if isinstance(key, str)]
            last_cleanup = data.get("last_cleanup_ms")
            if isinstance(last_cleanup, (int, float)):
                state["last_cleanup_ms"] = int(last_cleanup)
            attempts = data.get("repair_attempts")
            if isinstance(attempts, dict):
                clean_attempts = {}
                for key, val in attempts.items():
                    if isinstance(key, str) and isinstance(val, (int, float)):
                        clean_attempts[key] = int(val)
                state["repair_attempts"] = clean_attempts
            last_notice = data.get("last_repair_notice_ms")
            if isinstance(last_notice, (int, float)):
                state["last_repair_notice_ms"] = int(last_notice)
    except Exception:
        pass
    return state


def save_state(state):
    try:
        state_path = Path(STATE_FILE)
        state_dir = state_path.parent
        state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(state_dir, 0o700)
        except OSError:
            pass
        fd, tmp_name = tempfile.mkstemp(prefix=".notify-state.", dir=str(state_dir))
        tmp_path = Path(tmp_name)
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, state_path)
            try:
                os.chmod(state_path, 0o600)
            except OSError:
                pass
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except Exception:
                    pass
    except Exception:
        pass


def log_repair(lines):
    """Записать попытку ремонта в monitor.log (600, ротация >1MB)."""
    try:
        state_dir = Path(STATE_FILE).parent
        log_path = state_dir / "monitor.log"
        if state_dir.is_symlink() or log_path.is_symlink():
            return
        state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(state_dir, 0o700)
        except OSError:
            pass
        try:
            if log_path.stat().st_size > LOG_MAX_BYTES:
                os.replace(log_path, log_path.with_name(log_path.name + ".1"))
        except FileNotFoundError:
            pass
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        payload = "".join(
            f"{stamp} {_short(line, 400)}\n" for line in lines if line is not None
        )
        if not payload:
            return
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(log_path, flags, 0o600)
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            os.write(fd, payload.encode("utf-8", "replace"))
        finally:
            os.close(fd)
    except Exception:
        pass


def event_details(status):
    """Собрать активные события: key -> (title, detail, urgency)."""
    events = {}
    items = {}
    for item in status.get("items", []) or []:
        if isinstance(item, dict) and item.get("id"):
            items[item["id"]] = item

    relay = items.get("relay", {})
    internet = items.get("internet", {})
    if relay.get("level") == "fail" or internet.get("level") == "fail":
        parts = []
        if relay.get("level") == "fail":
            parts.append("Прокси: " + str(relay.get("detail") or "не работает"))
        if internet.get("level") == "fail":
            parts.append("Интернет: " + str(internet.get("detail") or "нет связи"))
        events["proxy_down"] = (
            "Прокси не работает",
            "; ".join(parts),
            "critical",
        )

    quota = status.get("quota") or {}
    accounts = quota.get("accounts")
    has_accounts = isinstance(accounts, (int, float)) and accounts > 0
    if has_accounts and quota.get("all_exhausted") is True:
        limits = items.get("limits", {})
        detail = str(limits.get("detail") or "все аккаунты исчерпали лимиты")
        if quota.get("stale") is True:
            detail = "По последним данным: " + detail
        events["limits_exhausted"] = (
            "Лимиты закончились на всех аккаунтах",
            detail,
            "normal",
        )

    services = items.get("services", {})
    if services.get("level") == "fail":
        events["services_down"] = (
            "Служба не работает",
            str(services.get("detail") or "есть неработающая служба"),
            "critical",
        )

    router = items.get("router", {})
    if router.get("level") == "fail":
        events["router_down"] = (
            "Роутер аккаунтов не работает",
            str(router.get("detail") or "роутер аккаунтов не отвечает"),
            "critical",
        )

    storage = items.get("storage", {})
    if storage.get("level") == "fail":
        events["storage_fail"] = (
            "Проблема с данными аккаунтов",
            str(storage.get("detail") or "файлы аккаунтов не локальные или недоступны"),
            "critical",
        )

    app = items.get("app", {})
    if app.get("level") == "fail":
        events["app_down"] = (
            "Codex не запущен",
            str(app.get("detail") or "приложение Codex не запущено"),
            "critical",
        )

    disk = items.get("disk", {})
    if disk.get("level") == "fail":
        events["disk_fail"] = (
            "Мало места на диске",
            str(disk.get("detail") or "недостаточно свободного места"),
            "critical",
        )

    return events


def run_cleanup_hourly(state, now_ms):
    last = state.get("last_cleanup_ms", 0)
    if not isinstance(last, (int, float)):
        last = 0
    if now_ms - last < CLEANUP_INTERVAL_MS:
        return False
    try:
        cleanup_mod = load_local_module("codex_cleanup", "cleanup.py")
        cleanup_mod.cleanup(quiet=True)
    except Exception:
        pass
    state["last_cleanup_ms"] = now_ms
    return True


def _repairable_failures(status):
    """Список id проблем, которые сторож умеет чинить (в стабильном порядке)."""
    if not isinstance(status, dict):
        return []
    found = set()
    items = status.get("items")
    if not isinstance(items, list):
        return []
    for item in items:
        if not isinstance(item, dict):
            continue
        iid = item.get("id")
        if iid not in REPAIRABLE_IDS:
            continue
        if item.get("level") == "fail" or item.get("ok") is False:
            found.add(iid)
    return [key for key in REPAIRABLE_IDS if key in found]


def _repair_notice_body(repair_result, repaired_keys):
    steps = repair_result.get("steps") if isinstance(repair_result, dict) else None
    texts = []
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, dict) and step.get("ok") and step.get("text"):
                text = _short(step.get("text"), 120)
                if text:
                    texts.append(text)
    if texts:
        body = "; ".join(texts)
        if len(body) > 300:
            body = body[:299] + "…"
        return body
    return "устранено: " + ", ".join(repaired_keys)


def run_cycle():
    try:
        status = hc.collect_status()
    except Exception:
        return
    if not isinstance(status, dict):
        return

    now_ms = int(time.time() * 1000)
    state = load_state()
    notified = state.get("notified")
    if not isinstance(notified, dict):
        notified = {}
        state["notified"] = notified
    attempts = state.get("repair_attempts")
    if not isinstance(attempts, dict):
        attempts = {}
        state["repair_attempts"] = attempts
    active_prev = set(key for key in state.get("active", []) if isinstance(key, str))

    changed = False
    failing_before = _repairable_failures(status)
    failing_before_set = set(failing_before)

    # Ключи, которые больше не fail, убираем из истории попыток ремонта.
    for key in list(attempts.keys()):
        if key not in failing_before_set:
            del attempts[key]
            changed = True

    due_keys = []
    for key in failing_before:
        last = attempts.get(key)
        if not isinstance(last, (int, float)) or (now_ms - last) >= REPAIR_RETRY_MS:
            due_keys.append(key)

    if failing_before and due_keys:
        repair_result = None
        repair_called = False
        try:
            repair_result = hc.repair()
            repair_called = True
        except Exception as exc:
            log_repair(
                [f"repair exception keys={','.join(failing_before)}: {_short(exc, 250)}"]
            )
        if repair_called:
            if not isinstance(repair_result, dict):
                repair_result = {}
            # Кулдаун для всех текущих проблем; исчезнувшие удалим после свежего статуса.
            for key in failing_before:
                attempts[key] = now_ms
            changed = True

            fresh = repair_result.get("status")
            if isinstance(fresh, dict):
                status = fresh
            else:
                try:
                    fresh2 = hc.collect_status()
                    if isinstance(fresh2, dict):
                        status = fresh2
                except Exception:
                    pass

            failing_after_set = set(_repairable_failures(status))
            for key in list(attempts.keys()):
                if key not in failing_after_set:
                    del attempts[key]
                    changed = True
            repaired_keys = [k for k in failing_before if k not in failing_after_set]

            overall_ok = bool(repair_result.get("ok"))
            steps = repair_result.get("steps")
            step_lines = []
            if isinstance(steps, list):
                for step in steps:
                    if isinstance(step, dict):
                        mark = "ok" if step.get("ok") else "fail"
                        step_lines.append(
                            f"step {mark}: {_short(step.get('text', ''), 250)}"
                        )
            still_fail = sorted(failing_after_set & failing_before_set)
            log_repair(
                [
                    f"repair attempt keys={','.join(failing_before)} overall_ok={overall_ok} "
                    f"still_fail={','.join(still_fail)} repaired={','.join(repaired_keys)} "
                    f"message={_short(repair_result.get('message', ''), 250)}",
                    *step_lines[:20],
                ]
            )

            if repaired_keys and overall_ok:
                last_notice = state.get("last_repair_notice_ms", 0)
                if not isinstance(last_notice, (int, float)):
                    last_notice = 0
                if now_ms - last_notice >= REPAIR_NOTICE_COOLDOWN_MS:
                    body = _repair_notice_body(repair_result, repaired_keys)
                    if notify_send("Сторож починил проблему", body, "normal"):
                        state["last_repair_notice_ms"] = now_ms
                        changed = True
                        log_repair(
                            [f"repair notice sent keys={','.join(repaired_keys)}"]
                        )

    # События и антиспам — по свежему статусу (после возможного ремонта).
    events = event_details(status)

    # Запоминаем, какие проблемы активны сейчас. last_notified_at по ключу
    # НЕ удаляем при восстановлении — это защищает от спама при мигании.
    active_now = set(events.keys())
    if active_now != active_prev:
        state["active"] = sorted(active_now)
        changed = True

    for key, (title, detail, urgency) in events.items():
        last = notified.get(key)
        if not isinstance(last, (int, float)):
            last = None
        if last is None or (now_ms - last) >= REPEAT_AFTER_MS:
            # Помечаем уведомлённым только при реально показанном уведомлении.
            if notify_send(title, detail, urgency):
                notified[key] = now_ms
                changed = True

    if run_cleanup_hourly(state, now_ms):
        changed = True

    if changed:
        save_state(state)


def main():
    once = "--once" in sys.argv[1:]
    if once:
        run_cycle()
        return 0
    while True:
        try:
            run_cycle()
        except KeyboardInterrupt:
            return 0
        except Exception:
            pass
        try:
            time.sleep(CHECK_INTERVAL)
        except KeyboardInterrupt:
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
