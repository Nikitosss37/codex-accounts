#!/usr/bin/env python3
"""Проверка состояния Codex Accounts для macOS (--json / --repair --json).

CLI:
  python3 health-check.py --json
  python3 health-check.py --repair --json
"""

import argparse
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

HOME = Path(os.environ.get("HOME") or Path.home())
ACCOUNTS_DIR = Path(os.environ.get("CODEX_ACCOUNTS_DIR") or Path(__file__).resolve().parent)
CODEX_DIR = HOME / ".codex"
MULTI_DIR = CODEX_DIR / "multi-auth"
POOL_PATH = MULTI_DIR / "openai-codex-accounts.json"
QUOTA_PATH = MULTI_DIR / "quota-cache.json"
BIND_DIR = Path(
    os.environ.get("CODEX_MULTI_AUTH_APP_BIND_DIR")
    or (HOME / ".local/state/codex-multi-auth/app-bind")
)
ALT_BIND_DIR = MULTI_DIR / "app-bind"
LAUNCH_AGENTS_DIR = HOME / "Library" / "LaunchAgents"
RELAY_HOST = "127.0.0.1"
RELAY_PORT = int(os.environ.get("RELAY_PORT") or 17890)
DEFAULT_ROUTER_PORT = 45857
UID = os.getuid() if hasattr(os, "getuid") else 0
SERVICE_LABELS = [
    ("com.codexaccounts.proxy-relay", True),
    ("com.codexaccounts.auth-sync", True),
]
GUI_LABEL = "com.codexaccounts.gui"
APP_CANDIDATES = (
    Path("/Applications/Codex.app"),
    HOME / "Applications" / "Codex.app",
    HOME / "Applications" / "Codex Multi Auth.app",
    Path("/Applications/Codex Multi Auth.app"),
    Path("/Applications/ChatGPT.app"),
    HOME / "Applications" / "ChatGPT.app",
)


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def _run(argv, timeout=5):
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except Exception:
        return None


def _has_launchctl():
    return bool(shutil.which("launchctl") or Path("/bin/launchctl").exists())


def launchctl_print(label):
    if not _has_launchctl():
        return False, "launchctl недоступен"
    proc = _run(["launchctl", "print", f"gui/{UID}/{label}"], timeout=4)
    if proc is None:
        return False, "launchctl не ответил"
    if proc.returncode == 0:
        state = "loaded"
        m = re.search(r"\bstate\s*=\s*([^\s]+)", proc.stdout or "")
        if m:
            state = m.group(1)
        return True, state
    detail = (proc.stderr or proc.stdout or "").strip().splitlines()
    return False, (detail[0][:120] if detail else f"код {proc.returncode}")


def _port_open(host, port, timeout=1.2):
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def _bind_state():
    for folder in (BIND_DIR, ALT_BIND_DIR):
        data = read_json(folder / "runtime-rotation-app-bind.json")
        if isinstance(data, dict):
            return data
    return {}


def router_port():
    env_port = os.environ.get("ROUTER_PORT")
    if env_port and env_port.isdigit():
        return int(env_port)
    st = _bind_state()
    try:
        port = int(st.get("port") or 0)
        if 0 < port < 65536:
            return port
    except Exception:
        pass
    for key in ("baseUrl", "statusPath"):
        m = re.search(r"127\.0\.0\.1:(\d+)", str(st.get(key) or ""))
        if m:
            return int(m.group(1))
    try:
        text = (CODEX_DIR / "config.toml").read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"openai_base_url\s*=\s*\"http://127\.0\.0\.1:(\d+)\"", text)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return DEFAULT_ROUTER_PORT


def _router_status():
    for folder in (BIND_DIR, ALT_BIND_DIR):
        data = read_json(folder / "runtime-rotation-app-bind-status.json")
        if isinstance(data, dict):
            return data
    return {}


def proxy_configured():
    data = read_json(ACCOUNTS_DIR / "proxy.json")
    if not isinstance(data, dict):
        return False
    server = str(data.get("server") or "").strip()
    if not server:
        return False
    if server.rstrip("/") in ("http://HOST:PORT", "HOST:PORT"):
        return False
    return True


def _plist_label(plist):
    try:
        with open(plist, "rb") as fh:
            data = plistlib.load(fh)
        if isinstance(data, dict) and data.get("Label"):
            return str(data["Label"])
    except Exception:
        pass
    return Path(plist).stem


def find_router_launch_agents():
    """Найти LaunchAgent официального роутера codex-multi-auth среди plist'ов."""
    result = []
    seen = set()
    candidates = []
    if LAUNCH_AGENTS_DIR.is_dir():
        try:
            candidates.extend(sorted(LAUNCH_AGENTS_DIR.glob("*.plist")))
        except Exception:
            pass
    st = _bind_state()
    extra = st.get("launchAgentPath")
    if extra:
        candidates.append(Path(str(extra)).expanduser())
    for plist in candidates:
        try:
            if not plist.is_file():
                continue
            if plist.name.startswith("com.codexaccounts."):
                continue
            raw = plist.read_text(encoding="utf-8", errors="ignore")
            low = raw.lower()
            if not (
                "codex-app-router" in low
                or "codex-multi-auth" in low
                or "runtime router" in low
                or "runtime-rotation" in low
            ):
                continue
            if "proxy-relay" in low or "auth-sync" in plist.name:
                continue
            label = _plist_label(plist)
            if label in seen:
                continue
            seen.add(label)
            result.append((label, str(plist)))
        except Exception:
            continue
    return result


def _read_app_version():
    for app in (
        Path("/Applications/Codex.app"),
        HOME / "Applications" / "Codex.app",
        Path("/Applications/ChatGPT.app"),
        HOME / "Applications" / "ChatGPT.app",
        Path("/Applications/Codex Multi Auth.app"),
        HOME / "Applications" / "Codex Multi Auth.app",
    ):
        info = app / "Contents" / "Info.plist"
        if not info.is_file():
            continue
        try:
            with open(info, "rb") as fh:
                data = plistlib.load(fh)
            ver = str(data.get("CFBundleShortVersionString") or data.get("CFBundleVersion") or "").strip()
            if ver:
                return ver, str(app)
            return "установлено", str(app)
        except Exception:
            return "установлено", str(app)
    return "", ""


def collect_version_block():
    ver, _app = _read_app_version()
    label = f"Codex {ver}" if ver else "macOS"
    return {
        "ok": True,
        "current": "macos",
        "current_version": ver or "macOS",
        "versions": [
            {
                "id": "macos",
                "label": label,
                "version": ver or "macOS",
                "active": True,
                "available": True,
            }
        ],
        "switching_supported": False,
    }


def check_internet():
    """Проверить связь через локальный прокси-релей без лишних API-запросов."""
    if not proxy_configured():
        return {
            "id": "internet",
            "title": "Интернет",
            "ok": False,
            "level": "fail",
            "detail": "proxy.json не заполнен — связь через прокси не проверялась",
        }
    if not _port_open(RELAY_HOST, RELAY_PORT, timeout=1.2):
        return {
            "id": "internet",
            "title": "Интернет",
            "ok": False,
            "level": "fail",
            "detail": f"прокси-релей {RELAY_HOST}:{RELAY_PORT} не отвечает",
        }
    sock = None
    try:
        sock = socket.create_connection((RELAY_HOST, RELAY_PORT), timeout=8.0)
        request = (
            "CONNECT chatgpt.com:443 HTTP/1.1\r\n"
            "Host: chatgpt.com:443\r\n\r\n"
        ).encode("ascii")
        sock.sendall(request)
        sock.settimeout(8.0)
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 4096:
            chunk = sock.recv(1024)
            if not chunk:
                break
            data += chunk
        first_line = data.split(b"\r\n", 1)[0].decode("iso-8859-1", "replace")
        parts = first_line.split()
        if len(parts) >= 2 and parts[0].startswith("HTTP/") and parts[1] == "200":
            return {
                "id": "internet",
                "title": "Интернет",
                "ok": True,
                "level": "ok",
                "detail": "связь через прокси-релей есть (CONNECT chatgpt.com:443)",
            }
        detail = first_line.strip()[:120] or "пустой ответ"
        return {
            "id": "internet",
            "title": "Интернет",
            "ok": False,
            "level": "fail",
            "detail": f"нет связи через прокси-релей: {detail}",
        }
    except socket.timeout:
        return {
            "id": "internet",
            "title": "Интернет",
            "ok": False,
            "level": "fail",
            "detail": "нет связи через прокси-релей: таймаут 8 с",
        }
    except Exception as exc:
        return {
            "id": "internet",
            "title": "Интернет",
            "ok": False,
            "level": "fail",
            "detail": f"нет связи через прокси-релей: {str(exc)[:120]}",
        }
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def _running_app_names():
    names = []
    checks = (
        ([
            "pgrep", "-x", "Codex"
        ], "Codex"),
        (["pgrep", "-x", "ChatGPT"], "ChatGPT"),
        (["pgrep", "-f", "Codex.app/Contents/MacOS/"], "Codex"),
        (["pgrep", "-f", "ChatGPT.app/Contents/MacOS/"], "ChatGPT"),
        (["pgrep", "-f", "Codex Multi Auth.app/Contents/MacOS/"], "Codex Multi Auth"),
    )
    for argv, name in checks:
        proc = _run(argv, timeout=3)
        if proc is not None and proc.returncode == 0 and (proc.stdout or "").strip():
            if name not in names:
                names.append(name)
    return names


def check_app():
    try:
        running = _running_app_names()
    except Exception:
        running = []
    installed = []
    for app in APP_CANDIDATES:
        try:
            if app.is_dir():
                installed.append(str(app))
        except Exception:
            continue
    if running:
        detail = "запущено: " + ", ".join(running)
        if installed:
            detail += f"; установлено: {installed[0]}"
        return {
            "id": "app",
            "title": "Приложение Codex",
            "ok": True,
            "level": "ok",
            "detail": detail,
        }
    if installed:
        return {
            "id": "app",
            "title": "Приложение Codex",
            "ok": True,
            "level": "warn",
            "detail": f"установлено, но не запущено: {installed[0]}",
        }
    return {
        "id": "app",
        "title": "Приложение Codex",
        "ok": False,
        "level": "fail",
        "detail": "приложение Codex/ChatGPT не найдено в /Applications и ~/Applications",
    }


def collect_status():
    now_ms = int(time.time() * 1000)
    items = []

    def item(iid, title, ok, level, detail):
        items.append(
            {
                "id": iid,
                "title": title,
                "ok": bool(ok),
                "level": level,
                "detail": detail,
            }
        )

    # Прокси-релей 127.0.0.1:17890 + LaunchAgent.
    tcp_ok = _port_open(RELAY_HOST, RELAY_PORT, timeout=1.5)
    loaded, lstate = launchctl_print("com.codexaccounts.proxy-relay")
    if tcp_ok and loaded:
        item(
            "relay",
            "Прокси",
            True,
            "ok",
            f"порт {RELAY_PORT} слушает, {lstate}; LaunchAgent загружен",
        )
    elif tcp_ok:
        item(
            "relay",
            "Прокси",
            True,
            "warn",
            f"порт {RELAY_PORT} слушает, но LaunchAgent не загружен ({lstate})",
        )
    else:
        item(
            "relay",
            "Прокси",
            False,
            "fail",
            f"порт {RELAY_PORT} не отвечает; LaunchAgent: {lstate}",
        )

    # Интернет через локальный прокси-релей (без лишних API-запросов).
    try:
        items.append(check_internet())
    except Exception as exc:
        items.append(
            {
                "id": "internet",
                "title": "Интернет",
                "ok": False,
                "level": "fail",
                "detail": f"ошибка проверки: {str(exc)[:120]}",
            }
        )

    # Роутер (порт из bind-state/config.toml).
    port = router_port()
    router_ok = _port_open("127.0.0.1", port, timeout=1.5)
    status_file = _router_status()
    state_val = str(status_file.get("state") or "")
    if router_ok:
        detail = f"порт {port} слушает"
        if state_val:
            detail += f", state={state_val}"
        item("router", "Роутер аккаунтов", True, "ok", detail)
    else:
        detail = f"порт {port} не отвечает"
        if state_val:
            detail += f", state={state_val}"
        item("router", "Роутер аккаунтов", False, "fail", detail)

    # Приложение Codex/ChatGPT (установлено и/или запущено).
    try:
        items.append(check_app())
    except Exception as exc:
        items.append(
            {
                "id": "app",
                "title": "Приложение Codex",
                "ok": False,
                "level": "fail",
                "detail": f"ошибка проверки: {str(exc)[:120]}",
            }
        )

    # LaunchAgents (launchctl print gui/<uid>/<label>).
    active = []
    missing_required = []
    not_loaded = []
    missing_optional = []
    for label, required in SERVICE_LABELS:
        plist = LAUNCH_AGENTS_DIR / f"{label}.plist"
        installed = plist.is_file()
        loaded_lbl, state_lbl = launchctl_print(label) if _has_launchctl() else (False, "launchctl недоступен")
        if loaded_lbl:
            active.append(label)
        elif installed:
            not_loaded.append(f"{label} ({state_lbl})")
        elif required:
            missing_required.append(label)
        else:
            missing_optional.append(label)
    gui_plist = LAUNCH_AGENTS_DIR / f"{GUI_LABEL}.plist"
    if gui_plist.is_file():
        gui_loaded, _gui_state = launchctl_print(GUI_LABEL)
        if gui_loaded:
            active.append(GUI_LABEL)

    if missing_required or not_loaded:
        problems = []
        if missing_required:
            problems.append("не установлены: " + ", ".join(missing_required))
        if not_loaded:
            problems.append("не загружены: " + ", ".join(not_loaded))
        detail = "; ".join(problems)
        if active:
            detail += "; работают: " + ", ".join(active)
        item("services", "Службы", False, "fail", detail)
    elif missing_optional:
        detail = "не установлены (необязательно): " + ", ".join(missing_optional)
        if active:
            detail += "; работают: " + ", ".join(active)
        item("services", "Службы", True, "warn", detail)
    else:
        detail = (
            "LaunchAgent загружены: " + ", ".join(active)
            if active
            else "нет загруженных LaunchAgent"
        )
        item("services", "Службы", True, "ok", detail)

    # Настройки прокси (предупреждение, если шаблон не заполнен).
    if proxy_configured():
        item("proxy", "Настройки прокси", True, "ok", "proxy.json заполнен")
    else:
        item(
            "proxy",
            "Настройки прокси",
            True,
            "warn",
            "proxy.json не заполнен — впишите server/username/password",
        )

    # Пул аккаунтов: файл есть и это корректный JSON.
    pool = None
    pool_detail = ""
    if not POOL_PATH.is_file():
        pool_detail = f"файл пула не найден: {POOL_PATH}"
    else:
        try:
            data = json.loads(POOL_PATH.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                pool_detail = "пул не является JSON-объектом"
            elif not isinstance(data.get("accounts"), list):
                pool_detail = "в пуле нет списка accounts"
            else:
                pool = data
        except Exception as exc:
            pool_detail = f"пул не читается как JSON ({str(exc)[:100]})"
    count = len(pool.get("accounts", [])) if isinstance(pool, dict) else 0
    if pool_detail:
        item("storage", "Данные аккаунтов", False, "fail", pool_detail)
    elif count > 0:
        item("storage", "Данные аккаунтов", True, "ok", f"пул корректен, аккаунтов: {count}")
    else:
        item(
            "storage",
            "Данные аккаунтов",
            True,
            "warn",
            "пул корректен, но пуст — добавьте аккаунт в окне кнопкой «+»",
        )

    # Диск.
    try:
        free = shutil.disk_usage(str(HOME)).free
        gb = free / (1024 ** 3)
        item("disk", "Место на диске", True, "ok" if gb >= 1.5 else "warn", f"{gb:.1f} ГБ свободно")
    except Exception as exc:
        item("disk", "Место на диске", False, "fail", f"не удалось проверить: {str(exc)[:100]}")

    version_block = collect_version_block()
    version_detail = (
        "macOS, переключение версий недоступно"
        if version_block["current_version"] == "macOS"
        else f"{version_block['current_version']} (macOS, переключение версий недоступно)"
    )
    item("version", "Версия Codex", True, "ok", version_detail)

    # Лимиты из кэша (для совместимости с окном GUI).
    quota = {
        "updated_at_ms": None,
        "age_min": None,
        "stale": True,
        "all_exhausted": False,
        "accounts": count,
    }
    try:
        if QUOTA_PATH.is_file():
            age_min = max(0.0, (time.time() - QUOTA_PATH.stat().st_mtime) / 60.0)
            quota = {
                "updated_at_ms": int(QUOTA_PATH.stat().st_mtime * 1000),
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

    fails = [it for it in items if not it.get("ok")]
    warns = [it for it in items if it.get("ok") and it.get("level") == "warn"]
    ok = not fails
    if fails:
        summary = "Есть проблемы: " + ", ".join(it["title"] for it in fails)
        if warns:
            summary += ". Предупреждения: " + ", ".join(it["title"] for it in warns)
    elif warns:
        summary = "Работает, есть предупреждения: " + ", ".join(it["title"] for it in warns)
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


def _atomic_write_json(path, payload, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.tmp-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_path, path)
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _kickstart(label, plist_path):
    """Перезапустить LaunchAgent: kickstart, при необходимости bootout+bootstrap."""
    if not _has_launchctl():
        return False, "launchctl недоступен"
    proc = _run(["launchctl", "kickstart", "-k", f"gui/{UID}/{label}"], timeout=8)
    if proc is not None and proc.returncode == 0:
        return True, "kickstart выполнен"
    if plist_path and Path(plist_path).is_file():
        _run(["launchctl", "bootout", f"gui/{UID}/{label}"], timeout=6)
        boot = _run(["launchctl", "bootstrap", f"gui/{UID}", str(plist_path)], timeout=8)
        if boot is not None and boot.returncode == 0:
            _run(["launchctl", "enable", f"gui/{UID}/{label}"], timeout=4)
            _run(["launchctl", "kickstart", "-k", f"gui/{UID}/{label}"], timeout=8)
            return True, "bootstrap + kickstart выполнены"
    detail = ""
    if proc is not None:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        detail = detail[0][:120] if detail else f"код {proc.returncode}"
    return False, detail or "не удалось перезапустить"


def repair():
    steps = []

    def add(ok, text):
        steps.append({"ok": bool(ok), "text": text})

    # 1. Пул аккаунтов: если файла нет — создать пустой безопасный.
    if not POOL_PATH.exists():
        try:
            empty_pool = {
                "version": 1,
                "affinityGeneration": 0,
                "activeIndex": 0,
                "activeIndexByFamily": {},
                "accounts": [],
            }
            _atomic_write_json(POOL_PATH, empty_pool, 0o600)
            add(True, f"создан пустой пул аккаунтов: {POOL_PATH}")
        except Exception as exc:
            add(False, f"не удалось создать пул аккаунтов: {str(exc)[:120]}")
    else:
        try:
            data = json.loads(POOL_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict) and isinstance(data.get("accounts"), list):
                add(True, "пул аккаунтов корректен")
            else:
                add(False, "пул аккаунтов повреждён — восстановите из резервной копии")
        except Exception:
            add(False, "пул аккаунтов не читается как JSON — восстановите из резервной копии")

    # 2. Наши LaunchAgents.
    for label, required in SERVICE_LABELS:
        plist = LAUNCH_AGENTS_DIR / f"{label}.plist"
        if not plist.is_file():
            if required:
                add(False, f"{label}: plist не установлен — запустите install.command")
            else:
                add(True, f"{label}: необязательный LaunchAgent не установлен")
            continue
        ok, msg = _kickstart(label, plist)
        add(ok, f"{label}: {msg}")

    # 3. Роутер: если порт не слушает — перезапустить официальный LaunchAgent.
    port = router_port()
    if _port_open("127.0.0.1", port, timeout=1.2):
        add(True, f"роутер уже работает (порт {port})")
    else:
        agents = find_router_launch_agents()
        if not agents:
            add(
                True,
                f"LaunchAgent роутера не найден (порт {port} закрыт) — запустите Codex Multi Auth.app или install.command",
            )
        else:
            restarted = False
            last_msg = ""
            for label, plist in agents:
                ok, msg = _kickstart(label, plist)
                last_msg = msg
                if ok:
                    deadline = time.time() + 4.0
                    while time.time() < deadline:
                        if _port_open("127.0.0.1", port, timeout=0.8):
                            add(True, f"роутер перезапущен: {label} (порт {port})")
                            restarted = True
                            break
                        time.sleep(0.3)
                    if restarted:
                        break
            if not restarted:
                add(False, f"не удалось перезапустить роутер (порт {port}): {last_msg or 'ошибка'}")

    # 4. Предупреждение о незаполненном proxy.json (не ошибка ремонта).
    if not proxy_configured():
        add(True, "ВНИМАНИЕ: proxy.json не заполнен — впишите свои данные прокси")

    status = collect_status()
    failed_steps = [s["text"] for s in steps if not s["ok"]]
    ok_all = all(bool(s["ok"]) for s in steps)
    if failed_steps:
        message = "Ремонт завершён с ошибками: " + "; ".join(failed_steps)
        if status.get("summary"):
            message += ". " + str(status["summary"])
    else:
        message = "Ремонт завершён. " + str(status.get("summary", ""))
    return {
        "ok": bool(ok_all and status.get("ok")),
        "steps": steps,
        "message": message,
        "status": status,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Проверка и ремонт Codex Accounts (macOS)")
    parser.add_argument("--json", action="store_true", help="вывести JSON")
    parser.add_argument("--repair", action="store_true", help="починить проблемы")
    args = parser.parse_args(argv)

    if args.repair:
        try:
            result = repair()
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result.get("ok") else 1
        except Exception as exc:
            err = {
                "ok": False,
                "steps": [],
                "message": "Ошибка ремонта: " + str(exc)[:200],
                "status": None,
            }
            print(json.dumps(err, ensure_ascii=False, indent=2))
            return 1

    try:
        status = collect_status()
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0 if status.get("ok") else 1
    except Exception as exc:
        err = {
            "checked_at_ms": int(time.time() * 1000),
            "ok": False,
            "summary": "Ошибка проверки: " + str(exc)[:200],
            "items": [],
            "version": collect_version_block(),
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
