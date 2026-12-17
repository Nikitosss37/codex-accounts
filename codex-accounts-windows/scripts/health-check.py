#!/usr/bin/env python3
"""Проверка состояния Codex Accounts для Windows (--json / --repair --json)."""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

HOME = Path(os.environ.get("USERPROFILE") or os.environ.get("HOME") or Path.home())
ACCOUNTS_DIR = Path(os.environ.get("CODEX_ACCOUNTS_DIR") or Path(__file__).resolve().parent)
CODEX_DIR = HOME / ".codex"
MULTI_DIR = CODEX_DIR / "multi-auth"
BIND_DIR = Path(os.environ.get("CODEX_MULTI_AUTH_APP_BIND_DIR") or (MULTI_DIR / "app-bind"))


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def bind_state():
    return read_json(BIND_DIR / "runtime-rotation-app-bind.json") or {}


def router_port():
    st = bind_state()
    try:
        port = int(st.get("port") or 0)
        if port > 0:
            return port
    except Exception:
        pass
    cfg = CODEX_DIR / "config.toml"
    try:
        text = cfg.read_text(encoding="utf-8", errors="ignore")
        import re
        m = re.search(r"openai_base_url\s*=\s*\"http://127\.0\.0\.1:(\d+)\"", text)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return 7481


def port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=1.2):
            return True
    except Exception:
        return False


def proxy_configured():
    pj = read_json(ACCOUNTS_DIR / "proxy.json")
    if not isinstance(pj, dict):
        return False
    server = str(pj.get("server") or "").strip()
    if not server:
        return False
    if server.rstrip("/") in ("http://HOST:PORT", "HOST:PORT"):
        return False
    return True


def collect_status():
    now_ms = int(time.time() * 1000)
    items = []

    def item(iid, title, ok, level, detail):
        items.append({
            "id": iid,
            "title": title,
            "ok": bool(ok),
            "level": level,
            "detail": detail,
        })

    # Роутер
    st = bind_state()
    port = router_port()
    status = read_json(BIND_DIR / "runtime-rotation-app-bind-status.json") or {}
    running = port_open(port)
    state_val = str(status.get("state") or "")
    if running and (state_val in ("running", "") or state_val == "running"):
        item("router", "Роутер аккаунтов", True, "ok", f"порт {port} слушает, state={state_val or 'running'}")
    else:
        item("router", "Роутер аккаунтов", False, "fail",
             f"порт {port} не отвечает, state={state_val or 'unknown'}")

    # Прокси
    if proxy_configured():
        item("relay", "Прокси", True, "ok", "proxy.json заполнен")
    else:
        item("relay", "Прокси", False, "warn",
             "proxy.json не заполнен — впишите server/username/password")
        item("internet", "Интернет", False, "warn", "сначала заполните proxy.json")

    # Приложение ChatGPT/Codex
    app_running = False
    try:
        out = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.lower()
        app_running = ("chatgpt.exe" in out) or ("codex.exe" in out)
    except Exception:
        pass
    item("app", "Приложение", True, "ok" if app_running else "warn",
         "ChatGPT/Codex запущено" if app_running else "приложение сейчас не запущено")

    # Версия (для чипа «Версия» в окне)
    item("version", "Версия Codex", True, "ok", "Windows-версия")

    # Аккаунты / вход
    pool = read_json(MULTI_DIR / "openai-codex-accounts.json")
    accounts = pool.get("accounts") if isinstance(pool, dict) else None
    count = len(accounts) if isinstance(accounts, list) else 0
    if count > 0:
        item("accounts", "Аккаунты", True, "ok", f"в пуле аккаунтов: {count}")
    else:
        item("accounts", "Аккаунты", False, "warn", "пул пуст — добавьте аккаунт в окне кнопкой «+»")

    auth_path = CODEX_DIR / "auth.json"
    if auth_path.is_file():
        item("auth", "Вход приложения", True, "ok", "auth.json на месте")
    else:
        item("auth", "Вход приложения", False, "warn",
             "auth.json появится после первого входа аккаунта")

    # Хранилище
    ok_storage = (MULTI_DIR / "openai-codex-accounts.json").is_file() or (ACCOUNTS_DIR / "accounts.txt").is_file()
    item("storage", "Данные", True if ok_storage else False,
         "ok" if ok_storage else "warn",
         "данные хранятся локально" if ok_storage else "файлы данных ещё не созданы")

    # Диск
    try:
        free = shutil.disk_usage(str(HOME)).free
        gb = free / (1024 ** 3)
        item("disk", "Диск", True, "ok" if gb >= 1.5 else "warn", f"{gb:.1f} ГБ свободно")
    except Exception:
        pass

    # Лимиты (кэш quota-cache.json)
    qpath = MULTI_DIR / "quota-cache.json"
    quota = None
    try:
        if qpath.is_file():
            age_min = max(0.0, (time.time() - qpath.stat().st_mtime) / 60.0)
            quota = {
                "updated_at_ms": int(qpath.stat().st_mtime * 1000),
                "age_min": round(age_min, 1),
                "stale": age_min > 30,
                "all_exhausted": False,
                "accounts": count,
            }
            level = "warn" if age_min > 30 else "ok"
            text = f"обновлено {int(age_min)} мин назад, аккаунтов: {count}"
            if age_min > 30:
                text += ", данные устарели"
            item("limits", "Лимиты", True, level, text)
        else:
            item("limits", "Лимиты", True, "warn", "данные о лимитах появятся после первого запроса")
    except Exception:
        pass

    fails = [i for i in items if i.get("level") == "fail"]
    warns = [i for i in items if i.get("level") == "warn"]
    ok = len(fails) == 0
    if not fails and not warns:
        summary = "Всё работает"
    elif not fails:
        summary = "Работает, есть предупреждения: " + ", ".join(i["title"] for i in warns)
    else:
        summary = "Есть проблемы: " + ", ".join(i["title"] for i in fails)

    cfg = CODEX_DIR / "config.toml"
    version = None
    if cfg.is_file():
        try:
            import re
            text = cfg.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r'^model\s*=\s*"([^"]+)"', text, re.M)
            if m:
                ver = m.group(1)
                version = {
                    "current": "new",
                    "current_version": ver,
                    "versions": [{
                        "id": "new", "label": ver, "version": ver,
                        "active": True, "available": True,
                    }],
                }
        except Exception:
            pass

    status_obj = {
        "checked_at_ms": now_ms,
        "ok": ok,
        "summary": summary,
        "items": items,
    }
    if version:
        status_obj["version"] = version
    if quota:
        status_obj["quota"] = quota
    return status_obj


def repair():
    steps = []
    port = router_port()
    if not port_open(port):
        cmd_path = None
        st = bind_state()
        cand = st.get("startupPath")
        if cand and Path(cand).is_file():
            cmd_path = Path(cand)
        if cmd_path is None:
            cand = ACCOUNTS_DIR / "router-launcher.ps1"
            if cand.is_file():
                try:
                    subprocess.Popen(
                        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                         "-WindowStyle", "Hidden", "-File", str(cand)],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    cmd_path = None
                    steps.append({"ok": True, "text": "роутер перезапущен через router-launcher.ps1"})
                except Exception as exc:
                    steps.append({"ok": False, "text": f"не удалось запустить роутер: {exc}"})
        if cmd_path is not None:
            try:
                subprocess.Popen(["cmd.exe", "/c", str(cmd_path)],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
                steps.append({"ok": True, "text": "роутер перезапущен через автозапуск"})
            except Exception as exc:
                steps.append({"ok": False, "text": f"не удалось запустить роутер: {exc}"})
        time.sleep(3)
    else:
        steps.append({"ok": True, "text": f"роутер уже работает (порт {port})"})

    if not proxy_configured():
        steps.append({"ok": False, "text": "proxy.json не заполнен — впишите свои данные прокси"})

    status = collect_status()
    msg = "Ремонт завершён. " + ("Всё работает" if status.get("ok") else "остались проблемы")
    return {
        "ok": status.get("ok", False),
        "steps": steps,
        "message": msg,
        "status": status,
    }


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--repair", action="store_true")
    args = parser.parse_args(argv)
    if args.repair:
        result = repair()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1
    status = collect_status()
    print(json.dumps(status, ensure_ascii=False, indent=2))
    return 0 if status.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
