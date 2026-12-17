#!/usr/bin/env python3
"""Резервные копии и восстановление данных Codex Accounts.

CLI:
  python3 backup.py --backup
  python3 backup.py --list
  python3 backup.py --restore <path>
"""

import argparse
import importlib.util
import json
import os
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
HOME = Path(os.environ.get("CODEX_BACKUP_HOME") or os.environ.get("HOME") or os.environ.get("USERPROFILE") or Path.home())
ACCOUNTS_DIR = Path(os.environ.get("CODEX_ACCOUNTS_DIR") or SCRIPT_DIR)
BACKUP_DIR = Path(
    os.environ.get("CODEX_BACKUP_DIR")
    or (HOME / "Documents" / "Codex-Аккаунты" / "Бэкапы")
)
CODEX_DIR = HOME / ".codex"
CONFIG_DIR = HOME / ".config/codex-accounts"

MAX_TOTAL_UNCOMPRESSED = 100 * 1024 * 1024  # 100 МБ
MAX_MANIFEST_SIZE = 256 * 1024
LIST_LIMIT = 20

# Ключ внутри архива -> путь назначения на диске (единый маппинг для backup/restore).
KEY_DESTINATIONS = {
    "accounts.txt": ACCOUNTS_DIR / "accounts.txt",
    "proxy.json": ACCOUNTS_DIR / "proxy.json",
    "proxies.json": ACCOUNTS_DIR / "proxies.json",
    "5sim.json": ACCOUNTS_DIR / "5sim.json",
    "gmail.json": ACCOUNTS_DIR / "gmail.json",
    "codex-config.toml": CODEX_DIR / "config.toml",
    "auth.json": CODEX_DIR / "auth.json",
    "multi-auth-accounts.json": CODEX_DIR / "multi-auth/openai-codex-accounts.json",
    "codex-app-version": CONFIG_DIR / "codex-app-version",
}

MANIFEST_NAME = "backup-manifest.json"
ALLOWED_ARCHIVE_NAMES = set(KEY_DESTINATIONS) | {MANIFEST_NAME}


def _ensure_private_dir(path):
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(path), 0o700)
    except Exception:
        pass


def _uniq_backup_path(prefix, now):
    _ensure_private_dir(BACKUP_DIR)
    for _ in range(120):
        name = f"{prefix}{now.strftime('%Y%m%d-%H%M%S')}.zip"
        candidate = BACKUP_DIR / name
        if not candidate.exists():
            return candidate
        now = now + timedelta(seconds=1)
    raise RuntimeError("не удалось подобрать имя файла копии")


def _write_zip_atomic(dest, files, manifest):
    """files: {key: bytes}. Атомарно пишет zip через .part рядом с dest."""
    _ensure_private_dir(dest.parent)
    fd, tmp_name = tempfile.mkstemp(
        prefix=dest.name + ".", suffix=".part", dir=str(dest.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        manifest_bytes = json.dumps(
            manifest, ensure_ascii=False, indent=2
        ).encode("utf-8")
        with os.fdopen(fd, "wb") as handle:
            with zipfile.ZipFile(handle, "w", zipfile.ZIP_DEFLATED) as zf:
                for key in sorted(files):
                    zf.writestr(key, files[key])
                zf.writestr(MANIFEST_NAME, manifest_bytes)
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


def create_backup(prefix="codex-backup-", extra=None):
    files = {}
    for key, src in KEY_DESTINATIONS.items():
        try:
            if src.is_file():
                files[key] = src.read_bytes()
        except Exception:
            continue
    now = datetime.now()
    created_at_ms = int(time.time() * 1000)
    dest = _uniq_backup_path(prefix, now)
    manifest = {
        "created_at_ms": created_at_ms,
        "files": sorted(files.keys()),
    }
    size = _write_zip_atomic(dest, files, manifest)
    result = {
        "ok": True,
        "path": str(dest),
        "size": int(size),
        "created_at_ms": created_at_ms,
        "message": "",
    }
    result["message"] = "Копия сохранена: " + _short_display_path(dest)
    if extra:
        result.update(extra)
    return result


def _short_display_path(path):
    text = str(path)
    prefix = str(HOME / "Documents") + "/"
    if text.startswith(prefix):
        return "Документы → " + text[len(prefix):]
    return text


def _read_manifest(zf):
    try:
        info = zf.getinfo(MANIFEST_NAME)
        if info.file_size > MAX_MANIFEST_SIZE:
            return None
        data = json.loads(zf.read(MANIFEST_NAME).decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def list_backups():
    if not BACKUP_DIR.is_dir():
        return {"ok": True, "backups": []}
    items = []
    try:
        entries = list(BACKUP_DIR.iterdir())
    except Exception as exc:
        return {"ok": False, "message": f"Не удалось прочитать каталог копий: {exc}"}
    for entry in entries:
        try:
            if not entry.is_file() or entry.suffix.lower() != ".zip":
                continue
            if entry.is_symlink():
                continue
            st = entry.stat()
            mtime_ms = int(st.st_mtime * 1000)
            created_ms = mtime_ms
            try:
                with zipfile.ZipFile(entry, "r") as zf:
                    manifest = _read_manifest(zf)
                    if manifest and isinstance(manifest.get("created_at_ms"), (int, float)):
                        created_ms = int(manifest["created_at_ms"])
            except Exception:
                pass
            label = datetime.fromtimestamp(created_ms / 1000.0).strftime("%d.%m.%Y %H:%M")
            items.append(
                {
                    "path": str(entry),
                    "name": entry.name,
                    "size": int(st.st_size),
                    "mtime_ms": mtime_ms,
                    "created_ms": created_ms,
                    "label": label,
                }
            )
        except Exception:
            continue
    items.sort(key=lambda x: (x["created_ms"], x["mtime_ms"]), reverse=True)
    return {"ok": True, "backups": items[:LIST_LIMIT]}


def _resolve_backup_path(raw):
    if not raw or not str(raw).strip():
        raise ValueError("не указан путь к копии")
    p = Path(str(raw).strip())
    if not p.is_absolute():
        p = BACKUP_DIR / p
    root = BACKUP_DIR.resolve()
    resolved = p.resolve()
    if resolved.parent != root:
        raise ValueError("путь должен находиться внутри каталога копий")
    if resolved.suffix.lower() != ".zip":
        raise ValueError("файл копии должен иметь расширение .zip")
    if not resolved.is_file():
        raise ValueError("файл копии не найден")
    return resolved


def _read_archive_checked(path):
    """Возвращает {key: bytes} только для известных ключей. Защита от path traversal/zip bomb."""
    result = {}
    total = 0
    try:
        zf = zipfile.ZipFile(path, "r")
    except Exception as exc:
        raise ValueError(f"не удалось открыть архив: {exc}")
    with zf:
        infos = zf.infolist()
        seen = set()
        for info in infos:
            name = info.filename
            if info.is_dir():
                continue
            if name not in ALLOWED_ARCHIVE_NAMES:
                raise ValueError(f"недопустимый файл в архиве: {name[:80]}")
            if name in seen:
                raise ValueError("архив содержит повторяющиеся записи")
            seen.add(name)
            if info.flag_bits & 0x1:
                raise ValueError("архив защищён паролем — не поддерживается")
            total += int(info.file_size)
            if total > MAX_TOTAL_UNCOMPRESSED:
                raise ValueError("архив слишком большой (лимит 100 МБ)")
            if name == MANIFEST_NAME:
                if info.file_size > MAX_MANIFEST_SIZE:
                    raise ValueError("слишком большой манифест")
                continue
            try:
                with zf.open(info, "r") as fh:
                    data = fh.read(int(info.file_size) + 1)
            except Exception as exc:
                raise ValueError(f"не удалось прочитать {name}: {exc}")
            if len(data) > MAX_TOTAL_UNCOMPRESSED:
                raise ValueError("архив слишком большой (лимит 100 МБ)")
            result[name] = data
        if not result:
            raise ValueError("в копии нет известных файлов для восстановления")
        # Проверяем манифест, если он есть (необязателен, но должен быть корректным JSON).
        if MANIFEST_NAME in seen:
            try:
                raw_manifest = zf.read(MANIFEST_NAME)
                parsed = json.loads(raw_manifest.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError("повреждён манифест копии")
            except ValueError as exc:
                if "повреждён манифест" in str(exc):
                    raise
                raise ValueError("повреждён манифест копии")
            except Exception:
                raise ValueError("повреждён манифест копии")
    return result


def _atomic_restore_file(dest, data):
    _ensure_private_dir(dest.parent)
    fd, tmp_name = tempfile.mkstemp(
        prefix=dest.name + ".", suffix=".part", dir=str(dest.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        # os.replace атомарно заменяет и обычный файл, и symlink (symlink не разыменовывается).
        os.replace(tmp_path, dest)
        try:
            dir_fd = os.open(str(dest.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except Exception:
            pass
    except Exception:
        try:
            tmp_path.unlink()
        except Exception:
            pass
        raise


def _restart_router():
    step = {"name": "router_restart", "ok": False, "message": ""}
    if os.environ.get("CODEX_BACKUP_NO_RESTART") == "1":
        step["ok"] = True
        step["message"] = "перезапуск пропущен (тестовый режим)"
        return step
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "restart", "codex-multi-auth-router.service"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            step["ok"] = True
            step["message"] = "служба роутера перезапущена"
        else:
            detail = (proc.stderr or proc.stdout or "").strip().replace("\n", " ")[:160]
            step["message"] = "служба роутера не перезапустилась" + (
                f": {detail}" if detail else f" (код {proc.returncode})"
            )
    except subprocess.TimeoutExpired:
        step["message"] = "перезапуск службы роутера не ответил за 5 с"
    except Exception as exc:
        step["message"] = "ошибка перезапуска службы роутера: " + str(exc)[:160]
    return step


def _load_version_switch():
    path = SCRIPT_DIR / "version-switch.py"
    spec = importlib.util.spec_from_file_location("codex_version_switch", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError("не удалось загрузить version-switch.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _restart_app(before_choice=None):
    step = {"name": "app_restart", "ok": False, "message": ""}
    if os.environ.get("CODEX_BACKUP_NO_RESTART") == "1":
        step["ok"] = True
        step["message"] = "перезапуск приложения пропущен (тестовый режим)"
        return step
    try:
        vs = _load_version_switch()
    except Exception as exc:
        step["message"] = "не удалось загрузить version-switch.py: " + str(exc)[:160]
        return step

    try:
        before = before_choice or vs.read_current()
        if before in ("old", "new"):
            vs.terminate_version(before)
        after = vs.read_current()
        if after in ("old", "new") and after != before:
            vs.terminate_version(after)
        expect_bin = vs._bin_for(after)
        ok, text = vs.launch_app(expect_bin=expect_bin, wait_seconds=8.0)
        step["ok"] = bool(ok)
        step["message"] = text or ("приложение запущено" if ok else "не удалось запустить приложение")
    except Exception as exc:
        step["message"] = "ошибка перезапуска приложения: " + str(exc)[:160]
    return step


def restore_backup(raw_path):
    path = _resolve_backup_path(raw_path)
    files = _read_archive_checked(path)

    before_choice = None
    if os.environ.get("CODEX_BACKUP_NO_RESTART") != "1":
        try:
            before_choice = _load_version_switch().read_current()
        except Exception:
            before_choice = None

    # Обязательная страховая копия текущего состояния перед восстановлением.
    safety = create_backup(prefix="codex-backup-before-restore-")

    restored = []
    for key in KEY_DESTINATIONS:
        if key not in files:
            continue
        dest = KEY_DESTINATIONS[key]
        _atomic_restore_file(dest, files[key])
        restored.append(key)

    steps = [
        {
            "name": "safety_backup",
            "ok": True,
            "message": "создана страховая копия: " + safety["path"],
        },
        {
            "name": "restore_files",
            "ok": True,
            "message": "восстановлено файлов: " + str(len(restored)),
        },
    ]
    steps.append(_restart_router())
    steps.append(_restart_app(before_choice))

    warnings = []
    for step in steps:
        if step["name"] in ("router_restart", "app_restart") and not step.get("ok"):
            warnings.append(step.get("message") or step["name"])
    message = "Восстановлено из копии " + path.name
    if warnings:
        message += ". Предупреждение: " + "; ".join(warnings)

    return {
        "ok": True,
        "path": str(path),
        "restored": restored,
        "safety_backup": safety["path"],
        "steps": steps,
        "message": message,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Резервные копии Codex Accounts")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--backup", action="store_true", help="создать копию")
    group.add_argument("--list", action="store_true", help="список копий")
    group.add_argument("--restore", dest="restore_path", metavar="PATH", help="восстановить из копии")
    args = parser.parse_args(argv)

    try:
        if args.backup:
            result = create_backup()
        elif args.list:
            result = list_backups()
        elif args.restore_path is not None:
            result = restore_backup(args.restore_path)
        else:
            result = {"ok": False, "message": "Не выбран режим: --backup, --list или --restore"}
    except Exception as exc:
        result = {"ok": False, "message": str(exc)[:300] or "ошибка"}

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
