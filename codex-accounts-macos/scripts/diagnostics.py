#!/usr/bin/env python3
"""Диагностика Codex Accounts для macOS (пути, порты, LaunchAgents, GUI).

CLI:
  python3 diagnostics.py            # краткий JSON-отчёт в stdout
  python3 diagnostics.py --json     # то же
  python3 diagnostics.py --export   # zip с отчётом (без секретов)
"""

import argparse
import json
import os
import platform
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

SCRIPT_DIR = Path(__file__).resolve().parent
HOME = Path(os.environ.get("HOME") or Path.home())
ACCOUNTS_DIR = Path(os.environ.get("CODEX_ACCOUNTS_DIR") or SCRIPT_DIR)
REPORT_DIR = Path(
    os.environ.get("CODEX_REPORT_DIR") or (HOME / "Documents" / "CodexAccountsReports")
)
CODEX_DIR = HOME / ".codex"
MULTI_DIR = CODEX_DIR / "multi-auth"
STATE_HOME = HOME / ".local" / "state" / "codex-accounts"
LOG_DIR = HOME / "Library" / "Logs" / "codex-accounts"
LAUNCH_DIR = HOME / "Library" / "LaunchAgents"
BIND_DIR = Path(
    os.environ.get("CODEX_MULTI_AUTH_APP_BIND_DIR")
    or (HOME / ".local/state/codex-multi-auth/app-bind")
)
ALT_BIND_DIR = MULTI_DIR / "app-bind"
RELAY_PORT = int(os.environ.get("RELAY_PORT") or 17890)
DEFAULT_ROUTER_PORT = 45857
UID = os.getuid() if hasattr(os, "getuid") else 0
SERVICE_LABELS = [
    "com.codexaccounts.proxy-relay",
    "com.codexaccounts.auth-sync",
    "com.codexaccounts.gui",
]
GUI_PATHS = [
    HOME / "Applications" / "Codex Accounts.app",
    HOME / "Applications" / "CodexAccounts.app",
    ACCOUNTS_DIR / "codex-accounts-gui",
]
APP_PATHS = [
    Path("/Applications/Codex.app"),
    HOME / "Applications" / "Codex.app",
    Path("/Applications/ChatGPT.app"),
    HOME / "Applications" / "ChatGPT.app",
]

EMAIL_RE = re.compile(r"([A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]*@([A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+)")
JWT_RE = re.compile(r"eyJ[A-Za-z0-9_\-]{4,}(?:\.[A-Za-z0-9_\-]+){1,2}")
BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]{8,}")
RT_RE = re.compile(r"\brt\.[A-Za-z0-9._\-]{6,}")
SK_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}")
PROXY_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)[^/\s:@]+(?::[^/\s@]*)?@")
KV_RE = re.compile(
    r'(?i)((?:password|passwd|secret|api[_-]?key|clientapikey|identitytoken|'
    r'accesstoken|refreshtoken|access[_-]?token|refresh[_-]?token|token|'
    r'authorization|cookie)\s*[:=]\s*)("[^"]*"|\'[^\']*\'|[^\s,;}\]\r\n]+)'
)


def sanitize_text(value):
    text = "" if value is None else str(value)
    text = PROXY_RE.sub(r"\1***@", text)
    text = JWT_RE.sub("***", text)
    text = RT_RE.sub("***", text)
    text = SK_RE.sub("***", text)
    text = BEARER_RE.sub("Bearer ***", text)
    text = KV_RE.sub(r'\1"***"', text)
    text = EMAIL_RE.sub(r"\1***@\2", text)
    return text


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def _run(argv, timeout=8):
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False
        )
    except Exception:
        return None


def _port_open(host, port, timeout=1.0):
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def router_port():
    env_port = os.environ.get("ROUTER_PORT")
    if env_port and env_port.isdigit():
        return int(env_port)
    for folder in (BIND_DIR, ALT_BIND_DIR):
        st = read_json(folder / "runtime-rotation-app-bind.json")
        if isinstance(st, dict):
            try:
                port = int(st.get("port") or 0)
                if 0 < port < 65536:
                    return port
            except Exception:
                pass
    try:
        text = (CODEX_DIR / "config.toml").read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"openai_base_url\s*=\s*\"http://127\.0\.0\.1:(\d+)\"", text)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return DEFAULT_ROUTER_PORT


def collect_ports():
    port = router_port()
    return {
        "relay": RELAY_PORT,
        "relay_open": _port_open("127.0.0.1", RELAY_PORT),
        "router": port,
        "router_open": _port_open("127.0.0.1", port),
    }


def collect_paths():
    return {
        "home": str(HOME),
        "accounts_dir": str(ACCOUNTS_DIR),
        "codex_dir": str(CODEX_DIR),
        "pool": str(MULTI_DIR / "openai-codex-accounts.json"),
        "proxy": str(ACCOUNTS_DIR / "proxy.json"),
        "proxies": str(ACCOUNTS_DIR / "proxies.json"),
        "config_toml": str(CODEX_DIR / "config.toml"),
        "auth_json": str(CODEX_DIR / "auth.json"),
        "state_dir": str(STATE_HOME),
        "logs_dir": str(LOG_DIR),
        "launch_agents_dir": str(LAUNCH_DIR),
        "backups_dir": str(HOME / "Documents" / "CodexAccountsBackups"),
        "reports_dir": str(REPORT_DIR),
    }


def _plist_info(path):
    info = Path(path) / "Contents" / "Info.plist"
    if not info.is_file():
        return None
    try:
        with open(info, "rb") as fh:
            data = plistlib.load(fh)
        if not isinstance(data, dict):
            return None
        return {
            "path": str(path),
            "name": str(data.get("CFBundleName") or data.get("CFBundleDisplayName") or Path(path).stem),
            "identifier": str(data.get("CFBundleIdentifier") or ""),
            "version": str(
                data.get("CFBundleShortVersionString")
                or data.get("CFBundleVersion")
                or "unknown"
            ),
            "executable": str(data.get("CFBundleExecutable") or ""),
        }
    except Exception:
        return {"path": str(path), "name": Path(path).stem, "identifier": "", "version": "unknown", "executable": ""}


def collect_gui():
    found = None
    for path in GUI_PATHS:
        if path.is_dir() and path.suffix == ".app":
            found = _plist_info(path)
            if found:
                break
        elif path.is_file():
            st = path.stat()
            found = {
                "path": str(path),
                "name": path.name,
                "identifier": "",
                "version": "binary",
                "size": int(st.st_size),
                "mtime_ms": int(st.st_mtime * 1000),
            }
            break
    return {
        "installed": found is not None,
        "artifact": found,
        "candidates": [str(p) for p in GUI_PATHS],
    }


def collect_app():
    for path in APP_PATHS:
        if path.is_dir():
            info = _plist_info(path)
            if info:
                return info
    return None


def _plist_label(plist):
    try:
        with open(plist, "rb") as fh:
            data = plistlib.load(fh)
        if isinstance(data, dict) and data.get("Label"):
            return str(data["Label"])
    except Exception:
        pass
    return Path(plist).stem


def _router_agent_labels():
    labels = []
    if not LAUNCH_DIR.is_dir():
        return labels
    try:
        plists = sorted(LAUNCH_DIR.glob("*.plist"))
    except Exception:
        return labels
    for plist in plists:
        try:
            if plist.name.startswith("com.codexaccounts.") or not plist.is_file():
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
            labels.append(_plist_label(plist))
        except Exception:
            continue
    return labels


def collect_launchagents():
    launchctl = shutil.which("launchctl") or ("/bin/launchctl" if Path("/bin/launchctl").exists() else None)
    labels = list(SERVICE_LABELS) + [l for l in _router_agent_labels() if l not in SERVICE_LABELS]
    result = {}
    for label in labels:
        plist = LAUNCH_DIR / f"{label}.plist"
        entry = {
            "label": label,
            "plist": str(plist),
            "plist_exists": plist.is_file(),
            "loaded": False,
            "state": "",
        }
        if not launchctl:
            entry["state"] = "launchctl недоступен"
            result[label] = entry
            continue
        proc = _run([launchctl, "print", f"gui/{UID}/{label}"], timeout=4)
        if proc is None:
            entry["state"] = "launchctl не ответил"
        elif proc.returncode == 0:
            entry["loaded"] = True
            m = re.search(r"\bstate\s*=\s*([^\s]+)", proc.stdout or "")
            entry["state"] = m.group(1) if m else "loaded"
        else:
            lines = (proc.stderr or proc.stdout or "").strip().splitlines()
            entry["state"] = lines[0][:120] if lines else f"код {proc.returncode}"
        result[label] = entry
    return result


def collect_version():
    app = collect_app()
    gui = collect_gui()
    return {
        "ok": True,
        "platform": "macos",
        "os": platform.platform(),
        "python": platform.python_version(),
        "app": app,
        "gui": gui,
        "version": {
            "current": "new",
            "current_version": (app or {}).get("version") or "macOS",
            "versions": [
                {
                    "id": "new",
                    "label": f"Codex {(app or {}).get('version')}" if app else "macOS",
                    "version": (app or {}).get("version") or "macOS",
                    "active": True,
                    "available": True,
                }
            ],
        },
    }


def collect_health():
    script = SCRIPT_DIR / "health-check.py"
    if not script.is_file():
        return {"error": "health-check.py не найден"}
    proc = _run([sys.executable, str(script), "--json"], timeout=30)
    if proc is None:
        return {"error": "health-check.py не ответил за 30 с"}
    raw = (proc.stdout or "").strip()
    if not raw:
        err = sanitize_text((proc.stderr or "").strip())[:200]
        return {"error": "health-check.py не вернул данные" + (": " + err if err else "")}
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
        return {"error": "health-check.py вернул не JSON-объект"}
    except Exception:
        return {"error": "health-check.py вернул не JSON"}


def _tail_lines(path, max_lines=200, max_bytes=512 * 1024):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - max_bytes)
            fh.seek(start)
            data = fh.read()
        text = data.decode("utf-8", "replace")
        lines = text.splitlines()
        if start > 0 and lines:
            lines = lines[1:]
        lines = [sanitize_text(line)[:1000] for line in lines[-max_lines:]]
        return "\n".join(lines)
    except FileNotFoundError:
        return None
    except Exception as exc:
        return "ошибка чтения: " + sanitize_text(str(exc))[:160]


def collect_processes():
    rows = []
    try:
        proc = subprocess.run(
            ["ps", "-axo", "uid=,pid=,command="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return rows
    keywords = ("codex", "chatgpt", "proxy-relay", "auth-sync", "codex-accounts", "auto-login")
    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            uid_val = int(parts[0])
            pid = int(parts[1])
        except ValueError:
            continue
        if uid_val != UID:
            continue
        cmdline = parts[2]
        low = cmdline.lower()
        if not any(k in low for k in keywords):
            continue
        cmdline = sanitize_text(cmdline).replace("\n", " ")
        if len(cmdline) > 400:
            cmdline = cmdline[:399] + "…"
        rows.append((pid, cmdline))
    rows.sort(key=lambda x: x[0])
    return rows[:100]


def _disk_line(mount):
    try:
        if not os.path.exists(str(mount)):
            return f"{mount}: нет доступа"
        usage = shutil.disk_usage(str(mount))
        total_gb = usage.total / (1024 ** 3)
        free_gb = usage.free / (1024 ** 3)
        pct = usage.free * 100.0 / usage.total if usage.total else 0.0
        return f"{mount}: всего {total_gb:.1f} ГБ, свободно {free_gb:.1f} ГБ ({pct:.1f}% свободно)"
    except Exception as exc:
        return f"{mount}: ошибка {sanitize_text(str(exc))[:120]}"


def collect_system():
    paths = collect_paths()
    ports = collect_ports()
    agents = collect_launchagents()
    gui = collect_gui()
    app = collect_app()
    lines = [
        "Дата: " + datetime.now().strftime("%d.%m.%Y %H:%M:%S"),
        "Система: " + " ".join(platform.uname()),
        "Платформа: " + platform.platform(),
        "Python: " + platform.python_version(),
        "Диск HOME: " + _disk_line(HOME),
        "",
        "Пути:",
    ]
    for key, value in paths.items():
        lines.append(f"  {key}: {value}")
    lines.extend(
        [
            "",
            "Порты:",
            f"  proxy-relay 127.0.0.1:{ports['relay']}: {'слушает' if ports['relay_open'] else 'не отвечает'}",
            f"  router 127.0.0.1:{ports['router']}: {'слушает' if ports['router_open'] else 'не отвечает'}",
            "LaunchAgents (launchctl print gui/%d/<label>):" % UID,
        ]
    )
    for label, entry in agents.items():
        state = ("loaded" + (f", state={entry['state']}" if entry["state"] else "")) if entry["loaded"] else entry["state"]
        lines.append(
            f"  {label}: {state}; plist={'есть' if entry['plist_exists'] else 'нет'}"
        )
    lines.append("")
    lines.append("GUI Codex Accounts:")
    if gui.get("installed") and gui.get("artifact"):
        art = gui["artifact"]
        lines.append(
            f"  путь: {art.get('path')}; версия: {art.get('version')}; id: {art.get('identifier') or '-'}"
        )
    else:
        lines.append("  не установлено (соберите build_gui.command или артефакт GitHub Actions)")
    lines.append("Приложение Codex/ChatGPT:")
    if app:
        lines.append(f"  путь: {app.get('path')}; версия: {app.get('version')}; id: {app.get('identifier') or '-'}")
    else:
        lines.append("  не найдено в /Applications или ~/Applications")
    lines.append("")
    lines.append("Процессы (codex/chatgpt/proxy/relay/gui):")
    procs = collect_processes()
    if not procs:
        lines.append("  нет подходящих процессов")
    else:
        for pid, cmdline in procs:
            lines.append(f"  {pid}: {cmdline}")
    return "\n".join(lines) + "\n"


def collect_logs():
    entries = {}
    candidates = []
    for name, path in (
        ("relay.log", STATE_HOME / "proxy-relay.log"),
        ("auth-sync.log", STATE_HOME / "auth-sync.log"),
    ):
        candidates.append((name, path))
    if LOG_DIR.is_dir():
        try:
            for path in sorted(LOG_DIR.glob("*.log")):
                candidates.append(("launchagents/" + path.name, path))
        except Exception:
            pass
    for name, path in candidates:
        tail = _tail_lines(path, 200)
        if tail is not None:
            entries["logs/" + name] = (tail + "\n").encode("utf-8")
    if not entries:
        entries["logs/empty.txt"] = "Логи не найдены.\n".encode("utf-8")
    return entries


def build_summary():
    health = collect_health()
    version = collect_version()
    paths = collect_paths()
    ports = collect_ports()
    agents = collect_launchagents()
    ok = bool(health.get("ok")) if isinstance(health, dict) and "ok" in health else True
    return {
        "ok": ok,
        "platform": "macos",
        "checked_at_ms": int(time.time() * 1000),
        "paths": paths,
        "ports": ports,
        "launchagents": agents,
        "gui": version["gui"],
        "app": version["app"],
        "version": version["version"],
        "health": health,
    }


def _write_zip_atomic(dest, entries):
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(dest.parent), 0o700)
    except Exception:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=dest.name + ".", suffix=".part", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            with zipfile.ZipFile(handle, "w", zipfile.ZIP_DEFLATED) as zf:
                for name, data in entries.items():
                    zf.writestr(name, data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, dest)
        return dest.stat().st_size
    except Exception:
        try:
            tmp_path.unlink()
        except Exception:
            pass
        raise


def _uniq_report_path(now):
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(REPORT_DIR), 0o700)
    except Exception:
        pass
    for _ in range(120):
        name = f"codex-diagnostics-{now.strftime('%Y%m%d-%H%M%S')}.zip"
        candidate = REPORT_DIR / name
        if not candidate.exists():
            return candidate
        now = now + timedelta(seconds=1)
    raise RuntimeError("не удалось подобрать имя файла отчёта")


def export_diagnostics():
    summary = build_summary()
    version = {
        "ok": True,
        "platform": "macos",
        "app": summary["app"],
        "gui": summary["gui"],
        "version": summary["version"],
    }
    entries = {
        "health.json": json.dumps(summary["health"], ensure_ascii=False, indent=2).encode("utf-8"),
        "summary.json": json.dumps(summary, ensure_ascii=False, indent=2).encode("utf-8"),
        "version.json": json.dumps(version, ensure_ascii=False, indent=2).encode("utf-8"),
        "system.txt": sanitize_text(collect_system()).encode("utf-8"),
    }
    entries.update(collect_logs())
    dest = _uniq_report_path(datetime.now())
    size = _write_zip_atomic(dest, entries)
    short = str(dest)
    prefix = str(HOME / "Documents") + "/"
    if short.startswith(prefix):
        short = "Документы → " + short[len(prefix):]
    return {
        "ok": True,
        "path": str(dest),
        "name": dest.name,
        "size": int(size),
        "message": "Отчёт сохранён: " + short,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Диагностический отчёт Codex Accounts (macOS)")
    parser.add_argument("--export", action="store_true", help="создать zip-отчёт")
    parser.add_argument("--json", action="store_true", help="вывести JSON")
    args = parser.parse_args(argv)

    if not args.export:
        try:
            summary = build_summary()
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0 if summary.get("ok") else 1
        except Exception as exc:
            result = {"ok": False, "message": sanitize_text(str(exc))[:300] or "ошибка"}
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 1

    try:
        result = export_diagnostics()
    except Exception as exc:
        result = {"ok": False, "message": sanitize_text(str(exc))[:300] or "ошибка"}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
