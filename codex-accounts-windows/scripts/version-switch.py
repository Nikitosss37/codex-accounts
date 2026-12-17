#!/usr/bin/env python3
"""Переключение версии приложения Codex (old / new).

CLI:
  python3 version-switch.py --status
  python3 version-switch.py --set old|new
"""

import argparse
import json
import os
import signal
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

HOME = Path(os.environ.get("HOME") or os.environ.get("USERPROFILE") or Path.home())
UID = os.getuid() if hasattr(os, "getuid") else 1000

OLD_BIN = HOME / ".local/opt/chatgpt-26.1209.41427/usr/lib/chatgpt/ChatGPT"
OLD_META = HOME / ".local/opt/chatgpt-26.1209.41427/usr/lib/chatgpt/resources/linux-package-metadata.json"
NEW_BIN = Path("/usr/lib/chatgpt/ChatGPT")
NEW_META = Path("/usr/lib/chatgpt/resources/linux-package-metadata.json")
FALLBACK_VERSIONS = {"old": "26.1209.41427", "new": "26.1212.32238"}

VERSION_STATE_FILE = HOME / ".config/codex-accounts/codex-app-version"
WRAPPER = HOME / ".local/bin/chatgpt"


def _short(value, limit=180):
    text = str(value or "").replace("\n", " ").replace("\r", " ").strip()
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _display_value():
    disp = (os.environ.get("DISPLAY") or "").strip()
    if disp:
        return disp
    for num in ("1", "0"):
        if os.path.exists(f"/tmp/.X11-unix/X{num}"):
            return f":{num}"
    return ":1"


def build_gui_env():
    env = os.environ.copy()
    env["HOME"] = str(HOME)
    env["DISPLAY"] = _display_value()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{UID}")
    if not env.get("DBUS_SESSION_BUS_ADDRESS"):
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{UID}/bus"
    path = env.get("PATH") or "/usr/local/bin:/usr/bin:/bin"
    local_bin = str(HOME / ".local/bin")
    if local_bin not in path.split(":"):
        path = local_bin + ":" + path
    env["PATH"] = path
    return env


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


def read_current():
    try:
        if VERSION_STATE_FILE.exists():
            txt = VERSION_STATE_FILE.read_text(encoding="utf-8", errors="replace").strip()
            if txt == "new":
                return "new"
    except Exception:
        pass
    return "old"


def build_status():
    current = read_current()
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


def _atomic_write_state_bytes(data):
    directory = VERSION_STATE_FILE.parent
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=".codex-app-version.", dir=str(directory))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, VERSION_STATE_FILE)
        try:
            os.chmod(VERSION_STATE_FILE, 0o600)
        except OSError:
            pass
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass


def write_state(choice):
    _atomic_write_state_bytes((choice + "\n").encode("utf-8"))


def snapshot_state():
    """Запомнить текущее содержимое файла версии (или его отсутствие)."""
    try:
        if VERSION_STATE_FILE.exists() or VERSION_STATE_FILE.is_symlink():
            return {"existed": True, "data": VERSION_STATE_FILE.read_bytes()}
    except Exception:
        pass
    return {"existed": False, "data": None}


def restore_state(snapshot):
    if snapshot.get("existed"):
        data = snapshot.get("data")
        if data is None:
            data = b"old\n"
        _atomic_write_state_bytes(data)
        return
    try:
        if VERSION_STATE_FILE.exists() or VERSION_STATE_FILE.is_symlink():
            VERSION_STATE_FILE.unlink()
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------- процессы


def _old_prefix():
    return str(HOME / ".local/opt/chatgpt-")


def _new_prefix():
    return "/usr/lib/chatgpt/"


def _prefix_for(version):
    return _old_prefix() if version == "old" else _new_prefix()


def _proc_owned(pid):
    try:
        return os.stat(f"/proc/{pid}").st_uid == UID
    except Exception:
        return False


def _exe_from_argv0(argv0):
    # Electron может перезаписать cmdline одной строкой «путь аргументы».
    return argv0.split(" ", 1)[0]


def _proc_exe_path(pid, argv0):
    try:
        target = os.readlink(f"/proc/{pid}/exe")
        if target.endswith(" (deleted)"):
            target = target[: -len(" (deleted)")]
        return os.path.realpath(target)
    except Exception:
        return os.path.realpath(_exe_from_argv0(argv0))


def _matches_prefix(exe, argv0, prefix):
    if exe.startswith(prefix) or argv0.startswith(prefix):
        return True
    try:
        if exe.startswith(os.path.realpath(prefix)):
            return True
    except Exception:
        pass
    return False


def _iter_codex_processes(version=None):
    """Процессы Codex текущего UID (включая ресурсы codex).

    version: None — обе версии, "old" — только старая, "new" — только новая.
    Процессы GUI аккаунтов не затрагиваются.
    """
    result = []
    self_pid = os.getpid()
    old_prefix = _old_prefix()
    new_prefix = _new_prefix()
    selected_prefix = _prefix_for(version) if version in ("old", "new") else None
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
        if not _proc_owned(pid):
            continue
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            if not raw:
                continue
            parts = [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]
            if not parts:
                continue
            argv0 = parts[0]
            if "codex-accounts-gui" in argv0:
                continue
            exe = _proc_exe_path(pid, argv0)
            if "codex-accounts-gui" in exe:
                continue
            matches_any = _matches_prefix(exe, argv0, old_prefix) or _matches_prefix(
                exe, argv0, new_prefix
            )
            if not matches_any:
                continue
            if selected_prefix is not None and not _matches_prefix(
                exe, argv0, selected_prefix
            ):
                continue
            result.append((pid, argv0, parts))
        except Exception:
            continue
    return result


def _main_processes():
    """Главные процессы ChatGPT (без --type=): (pid, real_exe)."""
    result = []
    old_real = os.path.realpath(str(OLD_BIN))
    new_real = os.path.realpath(str(NEW_BIN))
    for pid, argv0, parts in _iter_codex_processes():
        if "--type=" in " ".join(parts):
            continue
        exe = _proc_exe_path(pid, argv0)
        if exe in (old_real, new_real):
            result.append((pid, exe))
    return result


def _main_processes_for(binary):
    expected = os.path.realpath(str(binary))
    return [item for item in _main_processes() if item[1] == expected]


def _kill_pid(pid, sig):
    if not _proc_owned(pid):
        return
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def terminate_version(version, term_wait=3.0, kill_wait=2.0):
    """Завершить процессы ТОЛЬКО указанной версии (и только своего UID).

    SIGTERM, затем SIGKILL оставшимся. Возвращает список оставшихся процессов.
    """
    procs = _iter_codex_processes(version)
    if not procs:
        return []

    for pid, _argv0, _parts in procs:
        _kill_pid(pid, signal.SIGTERM)

    deadline = time.time() + term_wait
    while time.time() < deadline:
        if not _iter_codex_processes(version):
            return []
        time.sleep(0.2)

    remaining = _iter_codex_processes(version)
    for pid, _argv0, _parts in remaining:
        _kill_pid(pid, signal.SIGKILL)

    deadline = time.time() + kill_wait
    while time.time() < deadline:
        remaining = _iter_codex_processes(version)
        if not remaining:
            return []
        time.sleep(0.15)
    return _iter_codex_processes(version)


def launch_app(expect_bin=None, wait_seconds=8.0):
    """Запустить приложение через ~/.local/bin/chatgpt и дождаться нужного бинарника."""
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
    while time.time() < deadline:
        time.sleep(0.3)
        if expect_bin is not None:
            matched = _main_processes_for(expect_bin)
        else:
            matched = _main_processes()
        if matched:
            return True, "приложение запущено"
        rc = proc.poll()
        if rc is not None:
            if expect_bin is not None:
                matched = _main_processes_for(expect_bin)
            else:
                matched = _main_processes()
            if matched:
                return True, "приложение запущено"
            return False, f"приложение завершилось при запуске (код {rc})"
    return False, f"приложение не появилось за {int(wait_seconds)} с"


def _bin_for(version):
    return OLD_BIN if version == "old" else NEW_BIN


def _rollback(old_choice, snapshot, attempted_choice):
    """Вернуть старый state, убрать неудачный процесс и запустить старую версию."""
    notes = []
    try:
        restore_state(snapshot)
    except Exception as exc:
        notes.append(f"не удалось восстановить файл версии: {_short(exc, 80)}")
    try:
        leftover = terminate_version(attempted_choice)
        if leftover:
            notes.append(
                f"не удалось завершить процесс версии {attempted_choice} "
                f"(осталось: {len(leftover)})"
            )
    except Exception as exc:
        notes.append(f"ошибка завершения неудачного процесса: {_short(exc, 80)}")

    time.sleep(0.4)
    old_bin = _bin_for(old_choice)
    if not old_bin.is_file():
        notes.append("файл прежней версии не найден")
        return notes
    try:
        ok, text = launch_app(expect_bin=old_bin, wait_seconds=8.0)
    except Exception as exc:
        ok, text = False, _short(exc, 100)
    if ok:
        notes.append(f"прежняя версия {old_choice} запущена")
    else:
        notes.append(f"прежняя версия не запустилась: {text}")
    return notes


def set_version(choice):
    old_choice = read_current()
    if choice not in ("old", "new"):
        return {
            "ok": False,
            "current": old_choice,
            "message": f"Неизвестная версия: {choice!r}. Допустимо: old или new",
        }

    block = build_status()
    entry = next((v for v in block["versions"] if v["id"] == choice), None)
    if entry is None or not entry.get("available"):
        return {
            "ok": False,
            "current": old_choice,
            "message": f"Версия {choice} недоступна: не найден бинарник или метаданные",
        }

    ver = entry["version"]
    label = "рабочая" if choice == "old" else "новая"
    selected_bin = _bin_for(choice)
    snapshot = snapshot_state()
    same = choice == old_choice

    if same and _main_processes_for(selected_bin):
        # Уже запущена именно выбранная версия — ничего не перезапускаем.
        try:
            write_state(choice)
        except Exception as exc:
            return {
                "ok": False,
                "current": read_current(),
                "message": f"Не удалось сохранить выбор версии: {_short(exc, 120)}",
            }
        return {
            "ok": True,
            "current": choice,
            "message": f"Уже выбрана версия {ver} ({label}), приложение уже запущено",
        }

    try:
        write_state(choice)
    except Exception as exc:
        return {
            "ok": False,
            "current": old_choice,
            "message": f"Не удалось сохранить выбор версии: {_short(exc, 120)}",
        }

    if same:
        # Выбрана та же версия, но запущено не то приложение (или ничего).
        other = "new" if choice == "old" else "old"
        try:
            leftover = terminate_version(other)
        except Exception as exc:
            leftover = []
            try:
                restore_state(snapshot)
            except Exception:
                pass
            return {
                "ok": False,
                "current": read_current(),
                "message": f"Не удалось закрыть процессы другой версии: {_short(exc, 120)}",
            }
        if leftover:
            try:
                restore_state(snapshot)
            except Exception:
                pass
            return {
                "ok": False,
                "current": read_current(),
                "message": (
                    f"Не удалось закрыть процессы другой версии "
                    f"(осталось: {len(leftover)})"
                ),
            }

        time.sleep(0.4)
        ok, text = launch_app(expect_bin=selected_bin, wait_seconds=8.0)
        if ok:
            return {
                "ok": True,
                "current": choice,
                "message": f"Версия {ver} ({label}) выбрана, приложение запущено",
            }

        # Неудача: вернуть прежний state и убрать неудачный процесс.
        notes = []
        try:
            restore_state(snapshot)
        except Exception as exc:
            notes.append(f"не удалось восстановить файл версии: {_short(exc, 80)}")
        try:
            leftover = terminate_version(choice)
            if leftover:
                notes.append(f"осталось процессов: {len(leftover)}")
        except Exception as exc:
            notes.append(f"ошибка завершения процесса: {_short(exc, 80)}")
        suffix = "; ".join(notes)
        return {
            "ok": False,
            "current": read_current(),
            "message": (
                f"Не удалось запустить версию {ver} ({label}): {text}"
                + (f" ({suffix})" if suffix else "")
            ),
        }

    # Смена версии: state уже указывает новую (нужно обёртке), останавливаем
    # процессы только прежней версии, запускаем новую и проверяем бинарник.
    try:
        leftover = terminate_version(old_choice)
    except Exception as exc:
        try:
            restore_state(snapshot)
        except Exception:
            pass
        return {
            "ok": False,
            "current": read_current(),
            "message": f"Не удалось закрыть приложение прежней версии: {_short(exc, 120)}",
        }
    if leftover:
        try:
            restore_state(snapshot)
        except Exception:
            pass
        return {
            "ok": False,
            "current": read_current(),
            "message": (
                f"Не удалось закрыть приложение прежней версии "
                f"(осталось процессов: {len(leftover)})"
            ),
        }

    time.sleep(0.4)
    ok, text = launch_app(expect_bin=selected_bin, wait_seconds=8.0)
    if ok:
        return {
            "ok": True,
            "current": choice,
            "message": f"Версия переключена на {ver} ({label}), приложение перезапущено",
        }

    notes = _rollback(old_choice, snapshot, choice)
    return {
        "ok": False,
        "current": read_current(),
        "message": (
            f"Не удалось запустить версию {ver} ({label}): {text}. "
            + "; ".join(notes)
        ),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Переключение версии приложения Codex")
    parser.add_argument("--status", action="store_true", help="показать текущую версию (JSON)")
    parser.add_argument("--set", dest="set_id", default=None, help="выбрать old или new")
    parser.add_argument("--json", action="store_true", help="оставить для совместимости")
    args = parser.parse_args(argv)

    try:
        if args.set_id is not None:
            result = set_version(args.set_id.strip())
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result.get("ok") else 1
        result = build_status()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        if args.set_id is not None:
            try:
                cur = read_current()
            except Exception:
                cur = "old"
            result = {
                "ok": False,
                "current": cur,
                "message": "Ошибка переключения версии: " + _short(exc),
            }
        else:
            result = {
                "current": "old",
                "current_version": FALLBACK_VERSIONS["old"],
                "versions": [],
                "error": _short(exc),
            }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main())
