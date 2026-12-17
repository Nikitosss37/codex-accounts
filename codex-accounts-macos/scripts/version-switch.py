#!/usr/bin/env python3
"""Совместимый статус версии Codex для macOS.

GUI запускает version-switch.py --status при старте и ожидает JSON с полями
current/current_version/versions. Переключение old/new (два .deb-пакета) есть
только в Linux-версии; на macOS скрипт сообщает версию установленного
Codex/ChatGPT.app (или "macOS") и не пытается ничего переключать.

CLI:
  python3 version-switch.py --status
  python3 version-switch.py --set old|new
"""

import argparse
import json
import os
import plistlib
import sys
from pathlib import Path

HOME = Path(os.environ.get("HOME") or Path.home())
MESSAGE_NO_SWITCH = "Переключение версий Codex недоступно на macOS"
APP_CANDIDATES = (
    Path("/Applications/Codex.app"),
    HOME / "Applications" / "Codex.app",
    Path("/Applications/ChatGPT.app"),
    HOME / "Applications" / "ChatGPT.app",
    Path("/Applications/Codex Multi Auth.app"),
    HOME / "Applications" / "Codex Multi Auth.app",
)


def _short(value, limit=180):
    text = str(value or "").replace("\n", " ").replace("\r", " ").strip()
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _read_installed_app():
    """Вернуть (версия или '', путь приложения или '')."""
    for app in APP_CANDIDATES:
        try:
            if not app.exists():
                continue
        except Exception:
            continue
        info = app / "Contents" / "Info.plist"
        if info.is_file():
            try:
                with open(info, "rb") as fh:
                    data = plistlib.load(fh)
                if isinstance(data, dict):
                    ver = str(
                        data.get("CFBundleShortVersionString")
                        or data.get("CFBundleVersion")
                        or ""
                    ).strip()
                    if ver:
                        return ver, str(app)
            except Exception:
                pass
        return "", str(app)
    return "", ""


def build_status():
    ver, app_path = _read_installed_app()
    version = ver or "macOS"
    label = f"Codex {ver}" if ver else "macOS"
    result = {
        "ok": True,
        "current": "macos",
        "current_version": version,
        "versions": [
            {
                "id": "macos",
                "label": label,
                "version": version,
                "active": True,
                "available": True,
            }
        ],
        "switching_supported": False,
        "message": MESSAGE_NO_SWITCH,
    }
    if app_path:
        result["app_path"] = app_path
    return result


def set_version(choice):
    status = build_status()
    return {
        "ok": False,
        "current": status["current"],
        "message": f"{MESSAGE_NO_SWITCH}: {_short(choice, 40) or '—'}",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Статус версии Codex (macOS)")
    parser.add_argument("--status", action="store_true", help="показать текущую версию (JSON)")
    parser.add_argument("--set", dest="set_id", default=None, help="недоступно на macOS")
    parser.add_argument("--json", action="store_true", help="оставить для совместимости")
    args = parser.parse_args(argv)

    if args.set_id is not None:
        result = set_version(args.set_id.strip())
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1

    try:
        result = build_status()
    except Exception as exc:
        fallback = {
            "ok": True,
            "current": "macos",
            "current_version": "macOS",
            "versions": [
                {
                    "id": "macos",
                    "label": "macOS",
                    "version": "macOS",
                    "active": True,
                    "available": True,
                }
            ],
            "switching_supported": False,
            "warning": _short(exc, 120),
        }
        result = fallback
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
