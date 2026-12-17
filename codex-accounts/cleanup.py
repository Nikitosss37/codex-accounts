#!/usr/bin/env python3
"""Безопасная очистка мусора в папке codex-accounts.

CLI:
  python3 cleanup.py --json
  python3 cleanup.py
"""

import fnmatch
import json
import os
import shutil
import sys
import time
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
DAY = 24 * 60 * 60

PROTECTED_NAMES = {
    "accounts.txt",
    "proxy.json",
    "proxies.json",
    "5sim.json",
    "gmail.json",
    "auth.json",
    "codex-accounts-gui",
    "codex-accounts-gui.exe",
    "health-check.py",
    "version-switch.py",
    "monitor-notify.py",
    "cleanup.py",
}
PROTECTED_SUFFIXES = (
    ".py",
    ".mjs",
    ".ps1",
    ".sh",
    ".json",
    ".exe",
    ".cmd",
    ".service",
    ".desktop",
    ".pid",
)


def _is_protected(path):
    name = path.name
    if name in PROTECTED_NAMES:
        return True
    lowered = name.lower()
    for suffix in PROTECTED_SUFFIXES:
        if lowered.endswith(suffix):
            return True
    return False


def _inside(path, root):
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except Exception:
        return False


def cleanup(quiet=False):
    freed_bytes = 0
    removed_files = 0
    details = []
    now = time.time()
    root = SCRIPTS_DIR

    def log(text):
        details.append(text)
        if not quiet:
            print(text)

    def safe_file_delete(path, reason, threshold_seconds, base=root):
        nonlocal freed_bytes, removed_files
        try:
            if path.is_symlink():
                return
            if not path.is_file():
                return
            if not _inside(path, base):
                return
            if _is_protected(path):
                return
            st = path.stat()
            age = now - st.st_mtime
            if age <= threshold_seconds:
                return
            size = st.st_size
            path.unlink()
            freed_bytes += size
            removed_files += 1
            log(f"удалён {path.relative_to(root)} ({reason})")
        except FileNotFoundError:
            return
        except Exception as exc:
            log(f"не удалось удалить {path}: {exc}")

    # 1. __pycache__ в папке codex-accounts
    try:
        caches = list(root.glob("__pycache__"))
    except Exception:
        caches = []
    for cache_dir in caches:
        try:
            if cache_dir.is_symlink() or not cache_dir.is_dir():
                continue
            if not _inside(cache_dir, root):
                continue
            count = 0
            size = 0
            for base, _dirs, files in os.walk(cache_dir, followlinks=False):
                for fname in files:
                    fpath = Path(base) / fname
                    if fpath.is_symlink():
                        continue
                    try:
                        size += fpath.stat().st_size
                        count += 1
                    except OSError:
                        pass
            shutil.rmtree(cache_dir)
            freed_bytes += size
            removed_files += count
            log("удалён кэш __pycache__")
        except Exception as exc:
            log(f"не удалось удалить {cache_dir}: {exc}")

    # 2. Файлы в корне codex-accounts
    try:
        entries = sorted(root.iterdir())
    except Exception:
        entries = []
    for path in entries:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            name = path.name
            if _is_protected(path):
                continue

            # старый бэкап GUI (старше 1 дня)
            if fnmatch.fnmatch(name, "codex-accounts-gui.bak-*"):
                safe_file_delete(path, "старый бэкап GUI", 1 * DAY)
                continue

            # старые login-*.out.txt и *.log (старше 7 дней)
            if fnmatch.fnmatch(name, "login-*.out.txt") or fnmatch.fnmatch(name, "*.log"):
                safe_file_delete(path, "старый лог", 7 * DAY)
                continue

            # старые *.bak-* (старше 7 дней)
            if fnmatch.fnmatch(name, "*.bak-*"):
                safe_file_delete(path, "старый бэкап", 7 * DAY)
                continue

            # временные файлы (пустые или нет) — только старше 1 часа
            if name.endswith(".tmp") or name.endswith(".part"):
                safe_file_delete(path, "старый временный файл", 60 * 60)
                continue
        except FileNotFoundError:
            continue
        except Exception as exc:
            log(f"не удалось обработать {path}: {exc}")

    # 3. Старые файлы в codex-accounts/debug (старше 7 дней)
    debug_dir = root / "debug"
    try:
        debug_exists = debug_dir.is_dir() and not debug_dir.is_symlink()
    except Exception:
        debug_exists = False
    if debug_exists:
        for base, dirs, files in os.walk(debug_dir, topdown=True, followlinks=False):
            # не заходим в символические ссылки-каталоги
            dirs[:] = [
                d for d in dirs if not (Path(base) / d).is_symlink()
            ]
            for fname in files:
                fpath = Path(base) / fname
                safe_file_delete(fpath, "старый файл отладки", 7 * DAY, base=debug_dir)

    return {
        "freed_bytes": int(freed_bytes),
        "removed_files": int(removed_files),
        "details": details,
    }


def _format_size(num):
    n = float(num)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024 or unit == "ГБ":
            return f"{int(n)} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} ГБ"


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if "--json" in argv:
            result = cleanup(quiet=True)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            result = cleanup(quiet=False)
            print(
                f"Удалено файлов: {result['removed_files']}, "
                f"освобождено: {_format_size(result['freed_bytes'])}"
            )
        return 0
    except Exception as exc:
        if "--json" in argv:
            print(
                json.dumps(
                    {
                        "freed_bytes": 0,
                        "removed_files": 0,
                        "details": [f"ошибка очистки: {exc}"],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"Ошибка очистки: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
