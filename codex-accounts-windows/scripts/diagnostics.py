#!/usr/bin/env python3
"""Экспорт диагностического отчёта Codex Accounts (без секретов).

CLI:
  python3 diagnostics.py --export
"""

import argparse
import json
import os
import platform
import re
import shutil
import sqlite3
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
HOME = Path(os.environ.get("HOME") or os.environ.get("USERPROFILE") or Path.home())
REPORT_DIR = Path(
    os.environ.get("CODEX_REPORT_DIR")
    or (HOME / "Documents" / "Codex-Отчёты")
)

CODEX_DIR = HOME / ".codex"
MULTI_AUTH_DIR = CODEX_DIR / "multi-auth"
ROUTER_STATUS_PATH = (
    HOME / ".local/state/codex-multi-auth/app-bind/runtime-rotation-app-bind-status.json"
)
OBSERVABILITY_PATH = MULTI_AUTH_DIR / "runtime-observability.json"
QUOTA_CACHE_PATH = MULTI_AUTH_DIR / "quota-cache.json"
ACCOUNTS_JSON_PATH = MULTI_AUTH_DIR / "openai-codex-accounts.json"
RELAY_LOG_PATH = HOME / ".local/state/codex-accounts/proxy-relay.log"
APP_LOGS = [
    ("/tmp/chatgpt-oldapp.log", "chatgpt-oldapp.log"),
    ("/tmp/codex-accounts-gui.log", "codex-accounts-gui.log"),
]
LOGS_SQLITE = CODEX_DIR / "logs_2.sqlite"

SERVICES = [
    "codex-multi-auth-router.service",
    "codex-proxy-relay.service",
    "banner-watchdog.service",
    "codex-monitor.service",
    "codex-auth-sync.service",
]

SENSITIVE_KEY_PARTS = (
    "token",
    "key",
    "secret",
    "password",
    "passwd",
    "auth",
    "cookie",
    "provenance",
    "owner",
)

EMAIL_RE = re.compile(
    r"([A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]*@([A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+)"
)
PROXY_URL_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9+.\-]*://)[^/\s:@]+(?::[^/\s@]*)?@"
)
JWT_RE = re.compile(r"eyJ[A-Za-z0-9_\-]{4,}(?:\.[A-Za-z0-9_\-]+){1,2}")
RT_TOKEN_RE = re.compile(r"\brt\.[A-Za-z0-9._\-]{6,}")
SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}")
BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]{8,}")

_SENSITIVE_WORDS = (
    r"password|passwd|secret|api[_-]?key|clientapikey|identitytoken|"
    r"accesstoken|refreshtoken|access[_-]?token|refresh[_-]?token|"
    r"app[_-]?password|authorization|cookie|token"
)
KEY_VALUE_RE = re.compile(
    r'(?i)((?:^|[^A-Za-z0-9_])(?:"(?:' + _SENSITIVE_WORDS + r')"|(?:' + _SENSITIVE_WORDS + r'))\s*[:=]\s*)'
    r'("(?:[^"\\]|\\.)*"|\'[^\']*\'|[^\s,;}\]\r\n]+)'
)


def mask_email(value):
    text = str(value)
    if "@" not in text:
        return text
    return EMAIL_RE.sub(r"\1***@\2", text)


def sanitize_text(value):
    if value is None:
        return ""
    text = str(value)
    text = PROXY_URL_RE.sub(r"\1***@", text)
    text = JWT_RE.sub("***", text)
    text = RT_TOKEN_RE.sub("***", text)
    text = SK_TOKEN_RE.sub("***", text)
    text = BEARER_RE.sub("Bearer ***", text)

    def _kv(match):
        prefix, val = match.group(1), match.group(2)
        if val.startswith('"'):
            return prefix + '"***"'
        if val.startswith("'"):
            return prefix + "'***'"
        return prefix + "***"

    text = KEY_VALUE_RE.sub(_kv, text)
    text = EMAIL_RE.sub(r"\1***@\2", text)
    return text


def _is_sensitive_key(key):
    low = str(key).lower()
    return any(part in low for part in SENSITIVE_KEY_PARTS)


def sanitize_json(value, key=None):
    if key is not None:
        low = str(key).lower()
        if "email" in low and not any(p in low for p in ("owner", "provenance")):
            if isinstance(value, str):
                return mask_email(value)
            if value is None:
                return None
            if isinstance(value, (int, float, bool)):
                return value
            return "***"
        if _is_sensitive_key(key):
            return "***"
    if isinstance(value, dict):
        return {str(k): sanitize_json(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_json(v) for v in value]
    if isinstance(value, str):
        return sanitize_text(value)
    return value


def _safe_json_dumps(obj):
    text = json.dumps(sanitize_json(obj), ensure_ascii=False, indent=2)
    return sanitize_text(text)


def _run(argv, timeout=10, cwd=None):
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=cwd,
        check=False,
    )


def _json_bytes(obj):
    return _safe_json_dumps(obj).encode("utf-8")


def _load_json_file(path, missing_message=None):
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {"error": missing_message or f"файл не найден: {path.name}"}
    except Exception as exc:
        return {"error": "не удалось прочитать файл: " + sanitize_text(str(exc))[:200]}


def collect_health():
    script = SCRIPT_DIR / "health-check.py"
    if not script.is_file():
        return {"error": "health-check.py не найден"}
    try:
        proc = _run([sys.executable, str(script), "--json"], timeout=30, cwd=str(SCRIPT_DIR))
        raw = (proc.stdout or "").strip()
        if not raw:
            return {"error": "health-check.py не вернул данные" + (
                ": " + sanitize_text((proc.stderr or "").strip())[:200] if proc.stderr else ""
            )}
        try:
            data = json.loads(raw)
        except Exception:
            return {"error": "health-check.py вернул не JSON"}
        if proc.returncode != 0 and not isinstance(data, dict):
            return {"error": f"health-check.py завершился с кодом {proc.returncode}"}
        return data
    except subprocess.TimeoutExpired:
        return {"error": "health-check.py не ответил за 30 с"}
    except Exception as exc:
        return {"error": sanitize_text(str(exc))[:200]}


def collect_version():
    script = SCRIPT_DIR / "version-switch.py"
    if not script.is_file():
        return {"error": "version-switch.py не найден"}
    try:
        proc = _run([sys.executable, str(script), "--status"], timeout=15, cwd=str(SCRIPT_DIR))
        raw = (proc.stdout or "").strip()
        if not raw:
            return {"error": "version-switch.py не вернул данные"}
        try:
            return json.loads(raw)
        except Exception:
            return {"error": "version-switch.py вернул не JSON"}
    except subprocess.TimeoutExpired:
        return {"error": "version-switch.py не ответил за 15 с"}
    except Exception as exc:
        return {"error": sanitize_text(str(exc))[:200]}


def _human_size(num):
    n = float(num)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if n < 1024 or unit == "ТБ":
            return f"{n:.1f} {unit}" if unit != "Б" else f"{int(n)} Б"
        n /= 1024.0
    return f"{n:.1f} ТБ"


def _disk_line(mount):
    try:
        if not os.path.exists(mount):
            return f"{mount}: нет доступа"
        usage = shutil.disk_usage(mount)
        return (
            f"{mount}: всего {_human_size(usage.total)}, "
            f"свободно {_human_size(usage.free)} "
            f"({usage.free * 100.0 / usage.total:.1f}% свободно)"
        )
    except Exception as exc:
        return f"{mount}: ошибка {sanitize_text(exc)[:120]}"


def _chatgpt_package_version():
    variants = [
        ["dpkg-query", "-W", "-f=${Version}\n", "chatgpt"],
    ]
    for argv in variants:
        try:
            proc = _run(argv, timeout=5)
            out = (proc.stdout or "").strip()
            if proc.returncode == 0 and out:
                return out
        except Exception:
            pass
    for meta in (
        "/usr/lib/chatgpt/resources/linux-package-metadata.json",
        str(HOME / ".local/opt/chatgpt-26.1209.41427/usr/lib/chatgpt/resources/linux-package-metadata.json"),
    ):
        try:
            data = json.loads(Path(meta).read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("version"):
                return str(data["version"])
        except Exception:
            continue
    return "не удалось определить"


def _proc_list():
    keywords = (
        "codex",
        "chatgpt",
        "proxy",
        "relay",
        "monitor",
        "banner",
        "gui",
        "auto-login",
    )
    uid = os.getuid() if hasattr(os, "getuid") else -1
    rows = []
    try:
        entries = os.listdir("/proc")
    except Exception:
        return rows
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            if uid != -1 and os.stat(f"/proc/{pid}").st_uid != uid:
                continue
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            if not raw:
                continue
            parts = [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]
            if not parts:
                continue
            cmdline = " ".join(parts)
            low = cmdline.lower()
            if not any(k in low for k in keywords):
                continue
            cmdline = sanitize_text(cmdline).replace("\n", " ")
            if len(cmdline) > 400:
                cmdline = cmdline[:399] + "…"
            rows.append((pid, cmdline))
        except Exception:
            continue
    rows.sort(key=lambda x: x[0])
    return rows[:100]


def collect_system():
    lines = []
    lines.append("Дата: " + datetime.now().strftime("%d.%m.%Y %H:%M:%S"))
    try:
        uname = platform.uname()
        lines.append(
            "Система: " + " ".join(
                [uname.system, uname.release, uname.version, uname.machine]
            )
        )
    except Exception as exc:
        lines.append("Система: ошибка " + sanitize_text(exc)[:120])
    try:
        lines.append("Платформа: " + platform.platform())
        lines.append("Python: " + platform.python_version())
    except Exception:
        pass
    lines.append("Диск /: " + _disk_line("/"))
    if os.path.exists("/mnt/windows"):
        lines.append("Диск /mnt/windows: " + _disk_line("/mnt/windows"))
    else:
        lines.append("Диск /mnt/windows: не смонтирован")

    lines.append("")
    lines.append("Службы (systemctl --user is-active):")
    for unit in SERVICES:
        try:
            proc = _run(["systemctl", "--user", "is-active", unit], timeout=4)
            state = (proc.stdout or proc.stderr or "").strip() or "unknown"
        except subprocess.TimeoutExpired:
            state = "timeout"
        except Exception as exc:
            state = "ошибка: " + sanitize_text(exc)[:80]
        lines.append(f"  {unit}: {sanitize_text(state)}")

    try:
        proc = _run(
            [
                "systemctl", "--user", "list-units", "--type=service", "--all",
                "--no-legend", "--no-pager",
            ],
            timeout=5,
        )
        codex_units = [
            line.strip() for line in (proc.stdout or "").splitlines()
            if "codex" in line.lower()
        ]
        if codex_units:
            lines.append("Службы Codex в systemd:")
            for line in codex_units[:30]:
                lines.append("  " + sanitize_text(line)[:240])
    except Exception:
        pass

    lines.append("")
    lines.append("Пакет chatgpt: " + sanitize_text(_chatgpt_package_version())[:120])
    lines.append("")
    lines.append("Процессы (codex/chatgpt/proxy/monitor/gui):")
    procs = _proc_list()
    if not procs:
        lines.append("  нет подходящих процессов")
    else:
        for pid, cmdline in procs:
            lines.append(f"  {pid}: {cmdline}")
    return "\n".join(lines) + "\n"


def collect_router_status():
    return _load_json_file(ROUTER_STATUS_PATH)


def collect_observability():
    return _load_json_file(OBSERVABILITY_PATH)


def collect_quota_summary():
    quota = _load_json_file(QUOTA_CACHE_PATH)
    if isinstance(quota, dict) and quota.get("error"):
        return {"accounts": [], "error": quota["error"]}
    if not isinstance(quota, dict):
        return {"accounts": [], "error": "некорректный формат quota-cache.json"}
    by_id = quota.get("byAccountId")
    if not isinstance(by_id, dict):
        by_id = {}
    accounts_meta = []
    try:
        with open(ACCOUNTS_JSON_PATH, "r", encoding="utf-8-sig") as fh:
            acc_data = json.load(fh)
        if isinstance(acc_data, dict) and isinstance(acc_data.get("accounts"), list):
            accounts_meta = acc_data["accounts"]
    except Exception:
        accounts_meta = []

    now_ms = int(time.time() * 1000)

    def _entry(account_id, meta=None, index=None):
        q = by_id.get(account_id) if account_id else None
        email = ""
        if isinstance(meta, dict) and isinstance(meta.get("email"), str):
            email = mask_email(meta["email"])
        item = {
            "index": index,
            "email": email,
            "updatedAtMs": None,
            "updatedAgeMin": None,
            "status": None,
            "planType": None,
            "model": None,
            "primaryUsedPercent": None,
            "secondaryUsedPercent": None,
        }
        if isinstance(q, dict):
            updated = q.get("updatedAt")
            if isinstance(updated, (int, float)):
                item["updatedAtMs"] = int(updated)
                item["updatedAgeMin"] = round(max(0.0, (now_ms - updated) / 60000.0), 1)
            item["status"] = q.get("status")
            item["planType"] = q.get("planType")
            item["model"] = q.get("model")
            primary = q.get("primary")
            if isinstance(primary, dict):
                item["primaryUsedPercent"] = primary.get("usedPercent")
                item["primaryResetAtMs"] = primary.get("resetAtMs")
            secondary = q.get("secondary")
            if isinstance(secondary, dict):
                item["secondaryUsedPercent"] = secondary.get("usedPercent")
                item["secondaryResetAtMs"] = secondary.get("resetAtMs")
            item["hasCache"] = True
        else:
            item["hasCache"] = False
        return item

    result = []
    seen = set()
    for idx, meta in enumerate(accounts_meta):
        if not isinstance(meta, dict):
            continue
        acc_id = meta.get("accountId")
        if isinstance(acc_id, str):
            seen.add(acc_id)
        result.append(_entry(acc_id if isinstance(acc_id, str) else None, meta, idx))
    # Записи квоты без сопоставления с аккаунтом (без id/email в сводке).
    extra_index = len(result)
    for acc_id, q in by_id.items():
        if acc_id in seen:
            continue
        result.append(_entry(acc_id, None, extra_index))
        extra_index += 1

    return {
        "generated_at_ms": now_ms,
        "accountCount": len(result),
        "accounts": result,
    }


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
        return "ошибка чтения: " + sanitize_text(exc)[:160]


def collect_journal():
    parts = []
    for unit in SERVICES:
        try:
            proc = _run(
                [
                    "journalctl", "--user", "-u", unit, "--since", "24 hours ago",
                    "--no-pager", "-o", "short-iso", "-n", "200",
                ],
                timeout=10,
            )
            out = (proc.stdout or "").strip()
            if out:
                parts.append(f"===== {unit} =====")
                parts.extend(out.splitlines())
        except subprocess.TimeoutExpired:
            parts.append(f"===== {unit} =====\n(таймаут чтения журнала)")
        except Exception as exc:
            parts.append(f"===== {unit} =====\n(ошибка: {sanitize_text(exc)[:120]})")
    if not parts:
        return "Записей журнала за сутки нет.\n"
    lines = []
    for chunk in parts:
        lines.extend(chunk.splitlines())
    lines = lines[-200:]
    return sanitize_text("\n".join(line[:1000] for line in lines)) + "\n"


def collect_relay_log():
    tail = _tail_lines(RELAY_LOG_PATH, 200)
    if tail is None:
        return "Файл relay.log не найден.\n"
    return tail + "\n"


def collect_app_logs():
    parts = []
    for path, title in APP_LOGS:
        parts.append(f"===== {title} =====")
        tail = _tail_lines(path, 200)
        if tail is None:
            parts.append("(файл не найден)")
        else:
            parts.append(tail)
    return sanitize_text("\n".join(parts)) + "\n"


def collect_codex_errors():
    if not LOGS_SQLITE.is_file():
        return "Файл logs_2.sqlite не найден.\n"
    cutoff = int(time.time()) - 24 * 60 * 60
    rows = []
    error = None
    try:
        uri = f"file:{LOGS_SQLITE}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            cur = con.execute(
                "SELECT ts, level, target, feedback_log_body FROM logs "
                "WHERE ts >= ? AND level IN ('WARN', 'ERROR') "
                "ORDER BY ts DESC LIMIT 100",
                (cutoff,),
            )
            rows = cur.fetchall()
        finally:
            con.close()
    except Exception as exc:
        error = sanitize_text(str(exc))[:200]
    if error:
        return "Не удалось прочитать logs_2.sqlite: " + error + "\n"
    if not rows:
        return "За последние сутки записей WARN/ERROR нет.\n"
    lines = []
    for ts, level, target, body in reversed(rows):
        try:
            stamp = datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            stamp = str(ts)
        text = str(body or "").replace("\r", " ").replace("\n", " ")
        line = f"{stamp} [{level}] {target}: {text}"
        if len(line) > 500:
            line = line[:499] + "…"
        lines.append(line)
    return sanitize_text("\n".join(lines)) + "\n"


def _write_zip_atomic(dest, entries):
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(dest.parent), 0o700)
    except Exception:
        pass
    fd, tmp_name = tempfile.mkstemp(
        prefix=dest.name + ".", suffix=".part", dir=str(dest.parent)
    )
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
        try:
            dir_fd = os.open(str(dest.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except Exception:
            pass
        return dest.stat().st_size
    except Exception:
        try:
            tmp_path.unlink()
        except Exception:
            pass
        raise


def _uniq_report_path(now):
    base = REPORT_DIR
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(base), 0o700)
    except Exception:
        pass
    for _ in range(120):
        name = f"codex-diagnostics-{now.strftime('%Y%m%d-%H%M%S')}.zip"
        candidate = base / name
        if not candidate.exists():
            return candidate
        now = now + timedelta(seconds=1)
    raise RuntimeError("не удалось подобрать имя файла отчёта")


def export_diagnostics():
    entries = {
        "health.json": _json_bytes(collect_health()),
        "version.json": _json_bytes(collect_version()),
        "system.txt": sanitize_text(collect_system()).encode("utf-8"),
        "router-status.json": _json_bytes(collect_router_status()),
        "observability.json": _json_bytes(collect_observability()),
        "quota-summary.json": _json_bytes(collect_quota_summary()),
        "logs/journal.txt": sanitize_text(collect_journal()).encode("utf-8"),
        "logs/relay.log": sanitize_text(collect_relay_log()).encode("utf-8"),
        "logs/app-console.txt": sanitize_text(collect_app_logs()).encode("utf-8"),
        "logs/codex-errors.txt": sanitize_text(collect_codex_errors()).encode("utf-8"),
    }
    dest = _uniq_report_path(datetime.now())
    size = _write_zip_atomic(dest, entries)
    return {
        "ok": True,
        "path": str(dest),
        "name": dest.name,
        "size": int(size),
        "message": "Отчёт сохранён: Документы → Codex-Отчёты/" + dest.name,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Диагностический отчёт Codex Accounts")
    parser.add_argument("--export", action="store_true", help="создать zip-отчёт")
    args = parser.parse_args(argv)

    try:
        if not args.export:
            result = {"ok": False, "message": "Не выбран режим: --export"}
        else:
            result = export_diagnostics()
    except Exception as exc:
        result = {"ok": False, "message": sanitize_text(str(exc))[:300] or "ошибка"}

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
