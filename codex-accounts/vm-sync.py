#!/usr/bin/env python3
"""Синхронизация новых аккаунтов Codex с отдельными VM на Windows-хосте.

Назначение: следит за основным пулом (openai-codex-accounts.json) и для каждого
нового аккаунта без VM закрепляет прокси (account-proxies.json / proxies.json),
при необходимости проверяет токен через этот прокси, создаёт/стартует клон VM
из шаблона на Windows (SSH + временное задание SYSTEM + VBoxManage), загружает
в гостя данные одного аккаунта, чистит следы шаблона, меняет
hostname/machine-id/SSH-ключи, перезагружает VM, проверяет службы и данные,
затем добавляет backend в конфиг локального шлюза и перезапускает его службу.

Конфигурация: JSON по пути из CODEX_VM_SYNC_CONFIG или
~/.config/codex-multi-auth/vm-sync.json; пример и все поля —
vm-sync.example.json. Все пути, адреса, ключи и параметры берутся только из
конфига. Токены и пароли прокси не логируются (в состоянии — только sha256).

CLI: vm-sync.py [--loop] [--once] [--email EMAIL] [--dry-run]
  --loop     работать постоянно с интервалом poll_interval_sec (по умолчанию);
  --once     выполнить один проход и выйти;
  --email    обработать только указанный email;
  --dry-run  залогировать план, не трогая Windows/VM/шлюз.
Повторный запуск защищён неблокирующим fcntl.flock на lock_file; ошибка одного
аккаунта не прерывает цикл и сохраняется в состоянии с cooldown.
"""

import argparse
import base64
import copy
import errno
import fcntl
import hashlib
import json
import logging
import os
import math
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from contextlib import suppress
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

DEFAULT_CONFIG_REL = "~/.config/codex-multi-auth/vm-sync.json"

# Ожидаемые обрывы SSH при перезагрузке VM не должны засорять журнал трейсбеками.
logging.getLogger("paramiko").setLevel(logging.CRITICAL)


class ConfigError(Exception):
    """Ошибка чтения или валидации конфигурации."""


DEFAULTS = {
    "accounts_store": "~/.codex/multi-auth/openai-codex-accounts.json",
    "fallback_store": "~/.codex/multi-auth-fallback/openai-codex-accounts.json",
    "account_proxies": "~/.codex/multi-auth/account-proxies.json",
    "proxies_file": "~/codex-accounts/proxies.json",
    "quota_cache": "~/.codex/multi-auth/quota-cache.json",
    "deactivated_dir": "~/.local/state/codex-accounts",
    "gateway_config": "~/.config/codex-multi-auth/router-gateway.json",
    "gateway_service": "codex-router-gateway.service",
    "state_dir": "~/.local/state/codex-accounts",
    "log_file": "~/.local/state/codex-accounts/vm-sync.log",
    "state_file": "~/.local/state/codex-accounts/vm-sync-state.json",
    "lock_file": "~/.local/state/codex-accounts/vm-sync.lock",
    "windows": {
        "host": "", "port": 22, "user": "", "key": "",
        "admin_dir": "C:/Users/user/codex_admin",
        "vbox_user_home": "C:\\ProgramData\\CodexAccounts\\vbox",
        "vboxmanage": "C:\\Program Files\\Oracle\\VirtualBox\\VBoxManage.exe",
        "template_vm": "CodexTemplate", "template_snapshot": "clean-template",
        "basefolder": "C:\\ProgramData\\CodexAccounts\\vms",
    },
    "vm": {
        "name_prefix": "CodexAcc", "router_host": "",
        "router_port_base": 45900, "ssh_port_base": 22400,
        "memory_mb": 768, "cpus": 1, "vram_mb": 16, "cpuexecutioncap": 60,
        "ssh_key": "", "guest_router_port": 45857, "guest_ssh_port": 22,
    },
    "validate_account_token": True, "forbidden_machine_id": "",
    "validation_timeout_sec": 12,
    "poll_interval_sec": 8, "invalid_token_cooldown_sec": 600,
    "error_cooldown_sec": 120, "provision_timeout_sec": 180,
    "warmup_hours": 48,
    # Прогрев новых аккаунтов: доля трафика и дневной бюджет запросов по дням.
    # day_percents[0] — первый день после добавления; день с индексом >= len —
    # полный трафик. daily_budgets[i] — лимит запросов на i-й день (None/конец
    # списка — без лимита). cooldown_minutes — пауза аккаунту при выжигании.
    "warmup": {
        "enabled": True, "days": 3,
        "day_percents": [15, 35, 70, 100],
        "daily_budgets": [30, 80, 150],
        "cooldown_minutes": 30,
    },
}

_LOG_FD = None
_LOG_PATH = None
_STOP = False


# --- Логирование и атомарные файлы -----------------------------------------

def _open_log_fd():
    global _LOG_FD
    try:
        fd = os.open(str(_LOG_PATH), os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.fchmod(fd, 0o600)
        _LOG_FD = fd
    except OSError:
        _LOG_FD = None


def init_logging(cfg):
    """Создаёт state_dir (700) и открывает лог (600, ротация >1MB, без symlink)."""
    global _LOG_FD, _LOG_PATH
    state_dir = Path(cfg["state_dir"]).expanduser()
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with suppress(OSError):
        os.chmod(state_dir, 0o700)
    log_path = Path(cfg["log_file"]).expanduser()
    with suppress(OSError):
        log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if log_path.is_symlink():
        _LOG_FD = None
        return
    _LOG_PATH = str(log_path)
    with suppress(OSError):
        if log_path.lstat().st_size > 1024 * 1024:
            os.replace(log_path, Path(str(log_path) + ".1"))
    _open_log_fd()


def _rotate_log_if_needed():
    global _LOG_FD
    if _LOG_FD is None or not _LOG_PATH:
        return
    try:
        if os.fstat(_LOG_FD).st_size <= 1024 * 1024:
            return
        with suppress(OSError):
            os.close(_LOG_FD)
        _LOG_FD = None
        with suppress(OSError):
            os.replace(_LOG_PATH, _LOG_PATH + ".1")
        _open_log_fd()
    except OSError:
        pass


def log(msg):
    """Пишет строку с UTC-временем в stdout и (если открыт) log_file."""
    text = str(msg).replace("\r", " ").replace("\n", " ")
    line = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " " + text + "\n"
    with suppress(Exception):
        sys.stdout.write(line)
        sys.stdout.flush()
    if _LOG_FD is not None:
        with suppress(OSError):
            os.write(_LOG_FD, line.encode("utf-8", "replace"))
        _rotate_log_if_needed()


def scrub_secrets(text, extras=()):
    """Убирает из текста URL-креды, Bearer/JWT, поля секретов и явные секреты."""
    s = str(text)
    for extra in extras:
        if isinstance(extra, str) and len(extra) >= 4:
            s = s.replace(extra, "***")
    # Жадная часть логина/пароля: пароль может содержать '@'.
    s = re.sub(r"(?i)([a-z][a-z0-9+.-]*://)[^/\s]*@", r"\1***@", s)
    s = re.sub(r"(?i)(Bearer\s+)[^\s\"',;]+", r"\1***", s)
    s = re.sub(r"eyJ[A-Za-z0-9._-]{20,}", "***", s)
    s = re.sub(r'(?i)("(?:access_token|refresh_token|accessToken|refreshToken|password|secret|'
               r'api_key|clientApiKey)"\s*:\s*")[^"]*(")', r"\1***\2", s)
    return s


def load_json(path, default=None):
    """Читает JSON без перехода по symlink; отсутствие файла -> default."""
    p = Path(path).expanduser()
    if not p.exists() and not p.is_symlink():
        return default
    try:
        fd = os.open(str(p), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as e:
        if e.errno == errno.ENOENT:
            return default
        raise RuntimeError(f"cannot open {p.name}: {type(e).__name__}")
    try:
        with os.fdopen(fd, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception as e:
        raise RuntimeError(f"invalid JSON in {p.name}: {type(e).__name__}")


def atomic_write_json(path, data, mode=0o600):
    """Атомарно пишет JSON: temp рядом + fsync + replace, права mode."""
    p = Path(path).expanduser()
    if not p.parent.exists():
        p.parent.mkdir(parents=True, mode=0o700)
        with suppress(OSError):
            os.chmod(p.parent, 0o700)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp = p.parent / f".{p.name}.{os.getpid()}.{time.time_ns()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(str(tmp), mode)
        os.replace(str(tmp), str(p))
        with suppress(OSError):
            os.chmod(str(p), mode)
    except Exception:
        with suppress(OSError):
            os.unlink(str(tmp))
        raise


def acquire_lock(cfg):
    """Неблокирующая блокировка; fd или None, если замок уже занят."""
    p = Path(cfg["lock_file"]).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with suppress(OSError):
        os.chmod(p.parent, 0o700)
    fd = None
    try:
        fd = os.open(str(p), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with suppress(OSError):
            os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError as e:
        if fd is not None:
            os.close(fd)
        if e.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.ENOENT):
            return None
        raise


# --- Конфигурация -----------------------------------------------------------

def config_path():
    env = os.environ.get("CODEX_VM_SYNC_CONFIG")
    return Path(env).expanduser() if env else Path(DEFAULT_CONFIG_REL).expanduser()


def _deep_merge(base, override):
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _validate_config(cfg):
    def bad(key):
        raise ConfigError(f"invalid or empty config key: {key}")

    for key in ("accounts_store", "fallback_store", "account_proxies", "proxies_file", "quota_cache",
                "deactivated_dir", "gateway_config", "gateway_service", "state_dir", "log_file",
                "state_file", "lock_file"):
        if not isinstance(cfg.get(key), str) or not cfg[key].strip():
            bad(key)
    win = cfg.get("windows") if isinstance(cfg.get("windows"), dict) else bad("windows")
    for key in ("host", "user", "key", "admin_dir", "vbox_user_home", "vboxmanage",
                "template_vm", "template_snapshot", "basefolder"):
        if not isinstance(win.get(key), str) or not win[key].strip():
            bad(f"windows.{key}")
        if any(ch in win[key] for ch in "\"'`\r\n\x00"):
            bad(f"windows.{key} (forbidden character)")
    if isinstance(win.get("port"), bool) or not isinstance(win.get("port"), int) or not 1 <= win["port"] <= 65535:
        bad("windows.port")
    vm = cfg.get("vm") if isinstance(cfg.get("vm"), dict) else bad("vm")
    for key in ("name_prefix", "router_host", "ssh_key"):
        if not isinstance(vm.get(key), str) or not vm[key].strip():
            bad(f"vm.{key}")
        if any(ch in vm[key] for ch in "\"'`\r\n\x00"):
            bad(f"vm.{key} (forbidden character)")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", vm["name_prefix"]):
        bad("vm.name_prefix")
    for key in ("router_port_base", "ssh_port_base", "guest_router_port", "guest_ssh_port"):
        val = vm.get(key)
        if isinstance(val, bool) or not isinstance(val, int) or not 1 <= val <= 65535:
            bad(f"vm.{key}")
    if vm["router_port_base"] == vm["ssh_port_base"]:
        bad("vm.router_port_base equals vm.ssh_port_base")
    for key in ("memory_mb", "cpus", "vram_mb", "cpuexecutioncap"):
        val = vm.get(key)
        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
            bad(f"vm.{key}")
    if not isinstance(cfg.get("validate_account_token"), bool):
        bad("validate_account_token")
    fm = cfg.get("forbidden_machine_id", "")
    if not isinstance(fm, str) or (fm.strip() and not re.fullmatch(r"[0-9a-fA-F-]{32,36}", fm.strip())):
        bad("forbidden_machine_id")
    for key in ("validation_timeout_sec", "poll_interval_sec", "invalid_token_cooldown_sec",
                "error_cooldown_sec", "provision_timeout_sec"):
        val = cfg.get(key)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
            bad(key)
    if float(cfg["poll_interval_sec"]) <= 0:
        bad("poll_interval_sec")
    warmup = cfg.get("warmup_hours")
    if (isinstance(warmup, bool) or not isinstance(warmup, (int, float))
            or not math.isfinite(warmup) or warmup <= 0):
        bad("warmup_hours")
    warmup_cfg = cfg.get("warmup")
    if not isinstance(warmup_cfg, dict):
        bad("warmup")
    else:
        if not isinstance(warmup_cfg.get("enabled"), bool):
            bad("warmup.enabled")
        days = warmup_cfg.get("days")
        if isinstance(days, bool) or not isinstance(days, int) or days < 1:
            bad("warmup.days")
        percents = warmup_cfg.get("day_percents")
        if (not isinstance(percents, list) or not percents
                or any(isinstance(p, bool) or not isinstance(p, (int, float))
                       or not math.isfinite(p) or not 0 < p <= 100 for p in percents)):
            bad("warmup.day_percents")
        budgets = warmup_cfg.get("daily_budgets")
        if not isinstance(budgets, list) or any(
                isinstance(b, bool) or not isinstance(b, (int, float))
                or not math.isfinite(b) or b < 0 for b in budgets):
            bad("warmup.daily_budgets")
        cooldown = warmup_cfg.get("cooldown_minutes")
        if (isinstance(cooldown, bool) or not isinstance(cooldown, (int, float))
                or not math.isfinite(cooldown) or cooldown < 0):
            bad("warmup.cooldown_minutes")
    return cfg


def load_config(path=None):
    """Загружает JSON-конфиг, применяет дефолты и валидирует поля."""
    p = Path(path).expanduser() if path else config_path()
    if not p.exists():
        raise ConfigError(f"config not found: {p}")
    try:
        fd = os.open(str(p), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
    except OSError as e:
        raise ConfigError(f"cannot read config {p}: {e.strerror or type(e).__name__}")
    except json.JSONDecodeError as e:
        raise ConfigError(f"invalid config JSON in {p}: line {e.lineno}")
    if not isinstance(raw, dict):
        raise ConfigError("config must be a JSON object")
    return _validate_config(_deep_merge(DEFAULTS, raw))


# --- Имена, прокси, состояние, кандидаты, payload ---------------------------

def safe_account_name(email):
    local = str(email or "").split("@")[0]
    return re.sub(r"[^A-Za-z0-9._-]+", "_", local)[:60] or "account"


def token_sha256(token):
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def parse_proxy_url(s):
    """'http://user:pass@host:port' -> dict или None (нужны http/https, host, port)."""
    if not isinstance(s, str) or not s.strip():
        return None
    s = s.strip()
    if "://" not in s:
        s = "http://" + s
    try:
        parts = urlsplit(s)
        scheme, host = (parts.scheme or "").lower(), parts.hostname
        port = parts.port or (443 if scheme == "https" else 80 if scheme == "http" else None)
        if scheme not in ("http", "https") or not host or port is None or not 1 <= port <= 65535:
            return None
        return {
            "scheme": scheme, "host": host.lower(), "port": int(port),
            "username": unquote(parts.username) if parts.username is not None else None,
            "password": unquote(parts.password) if parts.password is not None else None,
        }
    except Exception:
        return None


def proxy_hostport(proxy_or_url):
    """Возвращает 'host:port' в нижнем регистре или None."""
    try:
        if isinstance(proxy_or_url, str):
            parsed = parse_proxy_url(proxy_or_url)
            return f"{parsed['host']}:{parsed['port']}" if parsed else None
        if isinstance(proxy_or_url, dict):
            if "host" in proxy_or_url and "port" in proxy_or_url:
                host, port = str(proxy_or_url.get("host") or "").strip().lower(), int(proxy_or_url["port"])
                return f"{host}:{port}" if host and 1 <= port <= 65535 else None
            server = proxy_or_url.get("server")
            if isinstance(server, str):
                parsed = parse_proxy_url(server)
                return f"{parsed['host']}:{parsed['port']}" if parsed else None
    except Exception:
        return None
    return None


LOCALE_BY_COUNTRY = {
    "FR": "fr_FR.UTF-8",
    "DE": "de_DE.UTF-8",
    "NL": "nl_NL.UTF-8",
    "CA": "en_CA.UTF-8",
    "US": "en_US.UTF-8",
    "GB": "en_GB.UTF-8",
    "AT": "de_AT.UTF-8",
    "BE": "fr_BE.UTF-8",
    "CH": "de_CH.UTF-8",
    "IT": "it_IT.UTF-8",
    "ES": "es_ES.UTF-8",
}


def locale_for_country(country):
    code = str(country or "").strip().upper()
    return LOCALE_BY_COUNTRY.get(code, "en_US.UTF-8")


def detect_proxy_geo(proxy_url, timeout=8.0):
    """Определяет TZ/локаль по IP прокси через ipinfo; ошибки -> Etc/UTC + en_US."""
    timezone, country = "Etc/UTC", ""
    parsed = parse_proxy_url(proxy_url) if proxy_url else None
    host = parsed["host"] if parsed else None
    if host:
        try:
            url = "https://ipinfo.io/" + quote(host, safe=".:-") + "/json"
            req = urllib.request.Request(url, headers={"Accept": "application/json",
                                                       "User-Agent": "codex-vm-sync/1"})
            with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            if isinstance(data, dict):
                tz = data.get("timezone")
                if isinstance(tz, str) and re.fullmatch(r"[A-Za-z0-9_+/-]+", tz.strip()):
                    timezone = tz.strip()
                if isinstance(data.get("country"), str):
                    country = data["country"].strip().upper()
        except Exception:
            pass
    return {"timezone": timezone, "locale": locale_for_country(country), "country": country}


def parse_env_file(text):
    """Разбирает простой KEY=VALUE env-файл в dict (без shell-интерпретации)."""
    out = {}
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key.strip()):
            out[key.strip()] = value.strip()
    return out


def build_router_env(proxy_url, timezone, locale):
    """Собирает содержимое /opt/codex-accounts/router.env для одной VM."""
    tz = str(timezone or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_+/-]+", tz):
        tz = "Etc/UTC"
    loc = str(locale or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.@-]+", loc):
        loc = "en_US.UTF-8"
    proxy = str(proxy_url or "").strip()
    for value in (proxy, tz, loc):
        if any(ch in value for ch in "\r\n\x00"):
            raise RuntimeError("invalid router.env value")
    return (
        "CODEX_MULTI_AUTH_DIR=/opt/codex-accounts/data\n"
        "CODEX_MULTI_AUTH_APP_BIND_DIR=/opt/codex-accounts/state\n"
        "CODEX_MULTI_AUTH_MODEL_CAPACITY_RETRY_MS=1800000\n"
        f"HTTP_PROXY={proxy}\n"
        f"HTTPS_PROXY={proxy}\n"
        "NO_PROXY=localhost,127.0.0.1,::1\n"
        "no_proxy=localhost,127.0.0.1,::1\n"
        "NODE_USE_ENV_PROXY=1\n"
        "CODEX_AUTH_RETRY_ALL_MAX_RETRIES=8\n"
        f"LANG={loc}\n"
        f"TZ={tz}\n"
    )


def load_proxy_candidates(path):
    """Читает proxies_file -> список {'url', 'hostport'} (креды только внутри url)."""
    data = load_json(path, default=[])
    out = []
    for item in data if isinstance(data, list) else []:
        try:
            if isinstance(item, dict):
                server = item.get("server")
                if not isinstance(server, str) or not server.strip():
                    continue
                server = server.strip() if "://" in server else "http://" + server.strip()
                parsed = parse_proxy_url(server)
                if not parsed:
                    continue
                user, password = item.get("username"), item.get("password")
                if user in (None, "") and parsed.get("username") is not None:
                    user, password = parsed.get("username"), parsed.get("password")
                scheme, host, port = parsed["scheme"], parsed["host"], parsed["port"]
                url = (f"{scheme}://{quote(str(user), safe='')}:"
                       f"{quote(str(password if password is not None else ''), safe='')}@{host}:{port}") \
                    if user not in (None, "") else f"{scheme}://{host}:{port}"
            elif isinstance(item, str):
                parts = item.strip().split(":")
                if len(parts) < 2:
                    continue
                host, port = parts[0].strip().lower(), int(parts[1])
                if not host or not 1 <= port <= 65535:
                    continue
                user, password = (parts[2] if len(parts) > 2 else ""), (":".join(parts[3:]) if len(parts) > 3 else "")
                url = (f"http://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}"
                       if user else f"http://{host}:{port}")
            else:
                continue
            out.append({"url": url, "hostport": f"{host}:{port}"})
        except Exception:
            continue
    return out


def find_proxy_binding(data, email):
    """Ищет привязку email без регистра -> (key, url, parsed|None)."""
    want = str(email or "").strip().lower()
    if not isinstance(data, dict) or not want:
        return None, None, None
    for key, value in data.items():
        if not isinstance(key, str) or key.startswith("_") or key.strip().lower() != want:
            continue
        if isinstance(value, str) and value.strip():
            url = value.strip()
            return key, url, parse_proxy_url(url)
        return key, None, None
    return None, None, None


def load_blocked_proxy_rules():
    """Необязательный локальный список запрещённых прокси (hosts/hostports)."""
    env = os.environ.get("CODEX_BLOCKED_PROXIES_FILE")
    home = Path(os.environ.get("HOME") or str(Path.home()))
    path = Path(env).expanduser() if isinstance(env, str) and env.strip() else home / ".config/codex-accounts/blocked-proxies.json"
    hosts, hostports = set(), set()
    try:
        data = load_json(path, default=None)
    except Exception:
        return hosts, hostports
    def add_item(item):
        if not isinstance(item, str) or not item.strip():
            return
        text = item.strip().lower()
        if "://" in text:
            try:
                parts = urlsplit(text)
            except Exception:
                return
            host = (parts.hostname or "").lower()
            if not host:
                return
            try:
                port = parts.port
            except Exception:
                port = None
            if port:
                hostports.add(f"{host}:{int(port)}")
            else:
                hosts.add(host)
        elif ":" in text and text.rsplit(":", 1)[1].isdigit():
            host, port = text.rsplit(":", 1)
            if host:
                hostports.add(f"{host}:{int(port)}")
        elif text:
            hosts.add(text)
    if isinstance(data, list):
        for item in data: add_item(item)
    elif isinstance(data, dict):
        for key in ("hosts", "hostports", "blocked"):
            val = data.get(key)
            if isinstance(val, list):
                for item in val: add_item(item)
    return hosts, hostports


def is_proxy_blocked_by_rules(proxy_or_url, rules):
    hosts, hostports = rules
    hp = proxy_hostport(proxy_or_url)
    if not hp:
        return False
    host = hp.rsplit(":", 1)[0]
    return hp in hostports or host in hosts


def ensure_account_proxy(cfg, email, dry_run=False):
    """Возвращает привязку прокси для email; при отсутствии закрепляет свободный."""
    path = Path(cfg["account_proxies"]).expanduser()
    try:
        data = load_json(path, default={})
    except Exception:
        raise RuntimeError("cannot read account-proxies")
    if not isinstance(data, dict):
        data = {}
    blocked_rules = load_blocked_proxy_rules()
    key, url, parsed = find_proxy_binding(data, email)
    if key and url:
        if parsed is None:
            raise RuntimeError("invalid existing proxy binding")
        if is_proxy_blocked_by_rules(url, blocked_rules):
            raise RuntimeError("blocked_proxy_binding")
        return {"key": key, "url": url, "hostport": proxy_hostport(parsed), "new": False}
    candidates = [c for c in load_proxy_candidates(cfg["proxies_file"])
                  if not is_proxy_blocked_by_rules(c["url"], blocked_rules)]

    def pick_free(current):
        occupied = set()
        for k, v in current.items():
            if isinstance(k, str) and not k.startswith("_") and isinstance(v, str) and v.strip():
                hp = proxy_hostport(v)
                if hp:
                    occupied.add(hp)
        for cand in candidates:
            if cand["hostport"] not in occupied:
                return cand
        return None

    chosen = pick_free(data)
    if not chosen:
        raise RuntimeError("no_free_proxy")
    if dry_run:
        log(f"dry-run: would bind proxy {chosen['hostport']} to {email}")
        return {"key": key or email, "url": chosen["url"], "hostport": chosen["hostport"], "new": True, "dry_run": True}
    try:
        fresh = load_json(path, default={})
        if isinstance(fresh, dict):
            data = fresh
    except Exception:
        pass
    key, url, parsed = find_proxy_binding(data, email)
    if key and url:
        if parsed is None:
            raise RuntimeError("invalid existing proxy binding")
        if is_proxy_blocked_by_rules(url, blocked_rules):
            raise RuntimeError("blocked_proxy_binding")
        return {"key": key, "url": url, "hostport": proxy_hostport(parsed), "new": False}
    chosen = pick_free(data)
    if not chosen:
        raise RuntimeError("no_free_proxy")
    new_data = dict(data)
    if "_comment" not in new_data:
        new_data["_comment"] = ""
    new_data[key or email] = chosen["url"]
    atomic_write_json(path, new_data, 0o600)
    log(f"bound proxy {chosen['hostport']} to {email}")
    return {"key": key or email, "url": chosen["url"], "hostport": chosen["hostport"], "new": True}


def _find_node_binary():
    node = shutil.which("node")
    if node:
        return node
    candidate = Path.home() / ".local/node/bin/node"
    if candidate.is_file() and os.access(str(candidate), os.X_OK):
        return str(candidate)
    return None


def _probe_script_path():
    env = os.environ.get("CODEX_PROBE_SCRIPT")
    if isinstance(env, str) and env.strip():
        return Path(env).expanduser()
    return Path(__file__).resolve().parent / "codex-probe.mjs"


def _validate_token_urllib(cfg, account, proxy_url):
    """Старый urllib-пробник; используется только если node/helper недоступны."""
    token = account.get("accessToken")
    headers = {"Authorization": f"Bearer {token}", "User-Agent": "Codex/26.1209.41427",
               "Accept": "application/json"}
    account_id = account.get("accountId")
    if account_id not in (None, ""):
        headers["ChatGPT-Account-ID"] = str(account_id)
    req = urllib.request.Request("https://chatgpt.com/backend-api/me", headers=headers, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    try:
        with opener.open(req, timeout=float(cfg.get("validation_timeout_sec", 12))) as resp:
            code = resp.getcode()
            return ("valid", "") if code is not None and 200 <= int(code) < 300 else ("error", f"HTTP {code}")
    except urllib.error.HTTPError as e:
        code = int(e.code)
        return ("invalid", f"HTTP {code}") if code in (401, 403) else ("error", f"HTTP {code}")
    except Exception as e:
        return "error", type(e).__name__


def validate_token(cfg, account, proxy_url):
    """GET /backend-api/me через прокси -> ('valid'|'invalid'|'error', detail)."""
    token = account.get("accessToken")
    if not isinstance(token, str) or not token.strip():
        return "error", "missing_token"
    headers = {"Authorization": f"Bearer {token}", "User-Agent": "Codex/26.1209.41427",
               "Accept": "application/json"}
    account_id = account.get("accountId")
    if account_id not in (None, ""):
        headers["ChatGPT-Account-ID"] = str(account_id)
    node = _find_node_binary()
    helper = _probe_script_path()
    if not node or not helper.is_file():
        return _validate_token_urllib(cfg, account, proxy_url)
    timeout_sec = float(cfg.get("validation_timeout_sec", 12))
    payload = {
        "url": "https://chatgpt.com/backend-api/me",
        "headers": headers,
        "proxy": proxy_url,
        "timeout_ms": int(timeout_sec * 1000),
    }
    env = os.environ.copy()
    env["NODE_NO_WARNINGS"] = "1"
    try:
        res = subprocess.run([node, str(helper)], input=json.dumps(payload),
                             capture_output=True, text=True,
                             timeout=max(5.0, timeout_sec + 5.0), env=env)
    except subprocess.TimeoutExpired:
        return "error", "probe_timeout"
    except (FileNotFoundError, PermissionError):
        return _validate_token_urllib(cfg, account, proxy_url)
    except Exception as e:
        return "error", type(e).__name__
    lines = [line.strip() for line in (res.stdout or "").splitlines() if line.strip()]
    if not lines:
        return "error", "probe_no_output"
    try:
        parsed = json.loads(lines[-1])
    except Exception:
        return "error", "probe_bad_json"
    if not isinstance(parsed, dict):
        return "error", "probe_bad_json"
    try:
        code = int(parsed.get("status") or 0)
    except (TypeError, ValueError):
        code = 0
    if 200 <= code < 300:
        return "valid", ""
    if code in (401, 403):
        return "invalid", f"HTTP {code}"
    err = parsed.get("error")
    if code:
        detail = f"HTTP {code}"
    elif isinstance(err, str) and err.strip():
        detail = scrub_secrets(err.strip(), extras=(token, proxy_url or ""))[:80]
    else:
        detail = "probe_error"
    return "error", detail


def invalid_token_backoff_sec(cfg, attempts):
    """Экспоненциальная пауза для невалидного токена: base*2^(n-1), максимум 24ч."""
    base = float(cfg.get("invalid_token_cooldown_sec", 600))
    n = max(1, int(attempts or 0))
    delay = base * (2 ** min(n - 1, 40))
    return min(86400.0, delay)


def pool_accounts(pool):
    if isinstance(pool, dict) and isinstance(pool.get("accounts"), list):
        return [a for a in pool["accounts"] if isinstance(a, dict)]
    return [a for a in pool if isinstance(a, dict)] if isinstance(pool, list) else []


def fallback_email_set(fallback):
    if isinstance(fallback, (set, frozenset, list, tuple)) and all(isinstance(x, str) for x in fallback):
        return {x.strip().lower() for x in fallback if x.strip()}
    return {acc["email"].strip().lower() for acc in pool_accounts(fallback)
            if isinstance(acc.get("email"), str) and acc["email"].strip()}


def gateway_backend_emails(gateway):
    backends = gateway.get("backends") if isinstance(gateway, dict) else None
    return {b["email"].strip().lower() for b in (backends if isinstance(backends, list) else [])
            if isinstance(b, dict) and isinstance(b.get("email"), str) and b["email"].strip()}


def load_state(cfg):
    data = load_json(cfg["state_file"], default=None)
    if not isinstance(data, dict):
        data = {"version": 1, "accounts": {}}
    data["version"] = 1
    raw = data.get("accounts")
    data["accounts"] = {str(k).strip().lower(): (v if isinstance(v, dict) else {})
                        for k, v in raw.items()} if isinstance(raw, dict) else {}
    return data


def save_state(cfg, state):
    state_dir = Path(cfg["state_dir"]).expanduser()
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with suppress(OSError):
        os.chmod(state_dir, 0o700)
    state["version"] = 1
    atomic_write_json(cfg["state_file"], state, 0o600)


def collect_candidates(cfg, pool, fallback, gateway, state, now=None, only_email=None):
    """Возвращает аккаунты пула, которым нужна VM (с учётом всех пропусков)."""
    now = time.time() if now is None else float(now)
    fallback_emails, gateway_emails = fallback_email_set(fallback), gateway_backend_emails(gateway)
    entries = state.get("accounts") if isinstance(state, dict) and isinstance(state.get("accounts"), dict) else {}
    deact_dir = Path(cfg["deactivated_dir"]).expanduser()
    only = only_email.strip().lower() if isinstance(only_email, str) and only_email.strip() else None
    out = []
    for acc in pool_accounts(pool):
        raw_email, token = acc.get("email"), acc.get("accessToken")
        if not isinstance(raw_email, str) or not raw_email.strip() or not isinstance(token, str) or not token.strip():
            continue
        email = raw_email.strip()
        lower = email.lower()
        if only is not None and lower != only:
            continue
        entry = entries.get(lower)
        if lower in gateway_emails:
            # Существующие backend'ы без нашей записи в state не трогаем.
            # Свою незавершённую запись (provisioning/error/vm_ready) доводим до ready.
            if not isinstance(entry, dict) or entry.get("status") == "ready":
                continue
        if lower in fallback_emails or acc.get("authInvalidatedAt"):
            continue
        marker = deact_dir / f"deactivated-{safe_account_name(email)}.json"
        try:
            if marker.exists() or marker.is_symlink():
                continue
        except OSError:
            pass
        sha = token_sha256(token)
        if isinstance(entry, dict):
            same_token = entry.get("token_sha256") == sha
            if same_token and entry.get("status") in ("invalid_token", "error"):
                try:
                    nra_f = float(entry.get("next_retry_at")) if entry.get("next_retry_at") is not None else 0.0
                except (TypeError, ValueError):
                    nra_f = 0.0
                if now < nra_f:
                    continue
        out.append({"email": email, "email_lower": lower, "account": acc, "token_sha256": sha})
    return out


def choose_vm_index(cfg, state, gateway, existing_indices=(), exclude_email=None):
    vm = cfg["vm"]
    rbase, sbase = int(vm["router_port_base"]), int(vm["ssh_port_base"])
    max_idx = min(65535 - rbase, 65535 - sbase)
    used = set(int(i) for i in existing_indices if isinstance(i, int) and 0 <= i <= max_idx)
    backends = gateway.get("backends") if isinstance(gateway, dict) else None
    exclude = (exclude_email or "").strip().lower()
    for b in backends if isinstance(backends, list) else []:
        if isinstance(b, dict):
            if str(b.get("email") or "").strip().lower() == exclude:
                continue
            try:
                idx = int(b.get("port")) - rbase
            except (TypeError, ValueError):
                continue
            if idx >= 0:
                used.add(idx)
    entries = state.get("accounts") if isinstance(state, dict) else None
    for key, entry in entries.items() if isinstance(entries, dict) else []:
        if isinstance(key, str) and key.strip().lower() == exclude:
            continue
        idx = entry.get("index") if isinstance(entry, dict) else None
        if isinstance(idx, int) and not isinstance(idx, bool) and idx >= 0:
            used.add(idx)
    idx = 0
    while idx in used:
        idx += 1
    if idx > max_idx:
        raise RuntimeError("no free vm index (port range exhausted)")
    return idx


def build_payloads(account, binding_key, binding_url, pool, account_proxies_data, quota_cache):
    """Собирает три JSON-документа для загрузки в гостя."""
    accounts_doc = {k: pool[k] for k in ("version", "affinityGeneration") if isinstance(pool, dict) and k in pool}
    family = pool.get("activeIndexByFamily") if isinstance(pool, dict) else None
    accounts_doc.update({
        "accounts": [account], "activeIndex": 0,
        "activeIndexByFamily": {str(k): 0 for k in family.keys()} if isinstance(family, dict) else {},
    })
    comment = account_proxies_data.get("_comment") if isinstance(account_proxies_data, dict) else ""
    comment = comment if isinstance(comment, str) else ""
    qc = quota_cache if isinstance(quota_cache, dict) else {}
    aid, source = account.get("accountId"), qc.get("byAccountId")
    by_account_id = {str(aid): source[str(aid)]} if aid not in (None, "") and isinstance(source, dict) and str(aid) in source else {}
    return {
        "openai-codex-accounts.json": accounts_doc,
        "account-proxies.json": {"_comment": comment, str(binding_key): binding_url},
        "quota-cache.json": {"version": qc.get("version") or 1, "byAccountId": by_account_id, "byEmail": {}},
    }


# --- Windows: клон/старт VM через временное SYSTEM-задание ------------------

def ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def win_join(base, name):
    return str(base).replace("/", "\\").rstrip("\\") + "\\" + name


def _enc_ps(ps):
    """Кодирует PowerShell-команду в -EncodedCommand (UTF-16LE base64)."""
    return base64.b64encode(str(ps).encode("utf-16le")).decode("ascii")


def _ps_script_wrapper(out_path, done_path, body_lines):
    lines = ["$ErrorActionPreference='Continue'",
             f"Start-Transcript -Path {ps_quote(out_path)} -Force | Out-Null",
             "try {"]
    lines.extend("  " + line for line in body_lines)
    lines.extend(["} catch { Write-Output ('PS_ERR: ' + $_.Exception.Message) }",
                  "Stop-Transcript | Out-Null",
                  f"New-Item -ItemType File -Force -Path {ps_quote(done_path)} | Out-Null"])
    return "\r\n".join(lines) + "\r\n"


def _run_windows_admin(cfg, body_lines, tag, timeout=None):
    """Выполняет PS-скрипт от SYSTEM через временное задание; возвращает вывод."""
    import paramiko

    w = cfg["windows"]
    admin_dir = str(w["admin_dir"]).replace("/", "\\").rstrip("\\")
    runid = uuid.uuid4().hex[:8]
    task_name = "CodexVmSyncRun"
    out_path = win_join(admin_dir, f"vmsync-{runid}.out")
    done_path = win_join(admin_dir, f"vmsync-{runid}.done")
    script_path = win_join(admin_dir, f"vmsync-{runid}.ps1")
    wait_sec = float(timeout if timeout is not None else max(60.0, float(cfg.get("provision_timeout_sec", 180))))
    ps1 = _ps_script_wrapper(out_path, done_path, body_lines)
    cli, sftp, started = paramiko.SSHClient(), None, False
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        try:
            cli.connect(str(w["host"]), port=int(w["port"]), username=str(w["user"]),
                        key_filename=str(Path(w["key"]).expanduser()),
                        timeout=10, banner_timeout=10, auth_timeout=10,
                        look_for_keys=False, allow_agent=False)
        except Exception as e:
            raise RuntimeError(f"windows ssh failed: {type(e).__name__}")
        mkdir_ps = f"New-Item -ItemType Directory -Force -Path '{admin_dir}' | Out-Null"
        exec_remote(cli, "powershell -NoProfile -EncodedCommand " + _enc_ps(mkdir_ps), timeout=20)
        sftp = cli.open_sftp()
        with sftp.open(script_path, "wb") as f:
            f.write(ps1.encode("utf-8"))
        arg_val = f'-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{script_path}"'
        reg_ps = (
            f"$a=New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '{arg_val}'; "
            "$p=New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest; "
            f"Unregister-ScheduledTask -TaskName '{task_name}' -Confirm:$false -ErrorAction SilentlyContinue; "
            f"Register-ScheduledTask -TaskName '{task_name}' -Action $a -Principal $p -Settings "
            "(New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
            "-ExecutionTimeLimit (New-TimeSpan -Minutes 30)) | Out-Null; "
            f"Start-ScheduledTask -TaskName '{task_name}'"
        )
        rc, _sout, serr = exec_remote(cli, "powershell -NoProfile -EncodedCommand " + _enc_ps(reg_ps), timeout=30)
        if rc != 0:
            raise RuntimeError(f"windows task start failed rc={rc}: {scrub_secrets(serr.strip())[:120]}")
        started = True
        deadline, done = time.time() + wait_sec, False
        while time.time() < deadline:
            if _STOP:
                raise RuntimeError("stopped")
            try:
                sftp.stat(done_path)
                done = True
                break
            except Exception:
                time.sleep(0.5)
        if not done:
            raise RuntimeError(f"windows task timeout ({tag})")
        try:
            with sftp.open(out_path, "rb") as f:
                output = f.read().decode("utf-8", "replace")
        except Exception:
            output = ""
        if "PS_ERR:" in output:
            m = re.search(r"PS_ERR:([^\r\n]*)", output)
            raise RuntimeError("windows ps error: " + scrub_secrets((m.group(1).strip() if m else output.strip())[:160]))
        return output
    finally:
        if cli.get_transport() is not None and cli.get_transport().is_active():
            cleanup_ps = (f"Stop-ScheduledTask -TaskName '{task_name}' -ErrorAction SilentlyContinue; "
                          f"Unregister-ScheduledTask -TaskName '{task_name}' -Confirm:$false -ErrorAction SilentlyContinue")
            with suppress(Exception):
                exec_remote(cli, "powershell -NoProfile -EncodedCommand " + _enc_ps(cleanup_ps), timeout=15)
        if sftp is not None:
            for path in (script_path, out_path, done_path):
                with suppress(Exception):
                    sftp.remove(path)
            with suppress(Exception):
                sftp.close()
        with suppress(Exception):
            cli.close()


def exec_remote(cli, cmd, timeout=20):
    """Выполняет команду по SSH -> (rc, stdout, stderr)."""
    stdin, stdout, stderr = cli.exec_command(cmd, timeout=timeout)
    chan = stdout.channel
    with suppress(Exception):
        chan.settimeout(timeout)
    with suppress(Exception):
        stdin.close()
    out, err = stdout.read().decode("utf-8", "replace"), stderr.read().decode("utf-8", "replace")
    return chan.recv_exit_status(), out, err


def list_existing_vm_indices(cfg):
    """Спрашивает Windows, какие VM name_prefix<N> уже есть (для выбора свободного индекса)."""
    w, vm = cfg["windows"], cfg["vm"]
    body = [
        f"$env:VBOX_USER_HOME={ps_quote(w['vbox_user_home'])}",
        f"$vbm={ps_quote(w['vboxmanage'])}",
        "foreach($line in (& $vbm list vms 2>$null)){ Write-Output ('VM ' + $line) }",
    ]
    out = _run_windows_admin(cfg, body, tag="listvms", timeout=60)
    pat = re.compile(r'VM\s+"?' + re.escape(str(vm["name_prefix"])) + r'(\d+)"?')
    return {int(m.group(1)) for m in pat.finditer(out)}


def ensure_vm_on_windows(cfg, index, vm_name):
    """Создаёт (если нужно) и запускает VM; проверяет коды возврата VBoxManage."""
    w, vm, q = cfg["windows"], cfg["vm"], ps_quote
    rport, sport = int(vm["router_port_base"]) + index, int(vm["ssh_port_base"]) + index
    router_rule = f"router,tcp,,{rport},,{int(vm['guest_router_port'])}"
    ssh_rule = f"ssh,tcp,,{sport},,{int(vm['guest_ssh_port'])}"
    body = [
        f"$env:VBOX_USER_HOME={q(w['vbox_user_home'])}",
        f"$vbm={q(w['vboxmanage'])}",
        f"$name={q(vm_name)}",
        "& $vbm showvminfo $name --machinereadable *> $null",
        "if($LASTEXITCODE -eq 0){",
        "  Write-Output ('EXISTS ' + $name)",
        "  $st0=(& $vbm showvminfo $name --machinereadable | Select-String '^VMState=').Line",
        "  if($st0 -notmatch '\"poweroff\"'){",
        "    & $vbm controlvm $name poweroff 2>$null | Out-Null",
        "    for($i=0; $i -lt 10; $i++){ Start-Sleep -Milliseconds 500; $st1=(& $vbm showvminfo $name --machinereadable | Select-String '^VMState=').Line; if($st1 -match '\"poweroff\"'){ break } }",
        "  }",
        "} else {",
        f"  & $vbm clonevm {q(w['template_vm'])} --snapshot {q(w['template_snapshot'])} --options=link --name $name --basefolder {q(w['basefolder'])} --register 2>&1 | ForEach-Object {{ Write-Output $_ }}",
        "  & $vbm showvminfo $name --machinereadable *> $null",
        "  if($LASTEXITCODE -ne 0){ throw 'clone_failed' }",
        "  Write-Output ('CREATED ' + $name)",
        "}",
        "foreach($r in @('ssh','router')){ & $vbm modifyvm $name --natpf1 delete $r 2>$null | Out-Null }",
        f"& $vbm modifyvm $name --memory {int(vm['memory_mb'])} --cpus {int(vm['cpus'])} --vram {int(vm['vram_mb'])} --audio-enabled off --usb off --nic1 nat --macaddress1 auto --cpuexecutioncap {int(vm['cpuexecutioncap'])} 2>&1 | Out-Null",
        "if($LASTEXITCODE -ne 0){ throw 'modifyvm_config_failed' }",
        f"& $vbm modifyvm $name --natpf1 {q(router_rule)} --natpf1 {q(ssh_rule)} 2>&1 | Out-Null",
        "if($LASTEXITCODE -ne 0){ throw 'modifyvm_nat_failed' }",
        "& $vbm startvm $name --type headless 2>&1 | ForEach-Object { Write-Output $_ }",
        "if($LASTEXITCODE -ne 0){ throw 'startvm_failed' }",
        "Start-Sleep -Seconds 1",
        "$st=(& $vbm showvminfo $name --machinereadable | Select-String '^VMState=').Line",
        "if($st -notmatch '\"running\"'){ throw ('not_running ' + $st) }",
        "Write-Output ('STATE ' + $st)",
        f"Write-Output ('PORTS {rport} {sport}')",
    ]
    out = _run_windows_admin(cfg, body, tag="ensure")
    if "STATE" not in out:
        raise RuntimeError("windows task finished without STATE")
    if f"PORTS {rport} {sport}" not in out:
        raise RuntimeError("windows task finished without expected PORTS")


# --- Гость: SSH, payload, провижининг, проверка -----------------------------

def _vm_connect(cfg, index, timeout=4, banner_timeout=6, auth_timeout=5):
    import paramiko

    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        cli.connect(str(cfg["vm"]["router_host"]), port=int(cfg["vm"]["ssh_port_base"]) + index,
                    username="codex", key_filename=str(Path(cfg["vm"]["ssh_key"]).expanduser()),
                    timeout=timeout, banner_timeout=banner_timeout, auth_timeout=auth_timeout,
                    look_for_keys=False, allow_agent=False)
        return cli
    except Exception:
        with suppress(Exception):
            cli.close()
        raise


def wait_for_vm_ssh(cfg, index, timeout=None, initial_delay=3.0):
    timeout = float(cfg.get("provision_timeout_sec", 180) if timeout is None else timeout)
    if initial_delay:
        time.sleep(initial_delay)
    deadline, last_err = time.time() + timeout, None
    while True:
        if _STOP:
            raise RuntimeError("stopped")
        try:
            return _vm_connect(cfg, index)
        except Exception as e:
            last_err = type(e).__name__
        if time.time() + 2.5 >= deadline:
            break
        time.sleep(2.5)
    raise RuntimeError(f"vm ssh timeout ({last_err or 'error'})")


def wait_for_vm_reconnect(cfg, index, old_boot_id="", initial_delay=4.0, timeout=None):
    """Ждёт перезагрузку VM (новый boot_id) и возвращает новое SSH-подключение."""
    timeout = float(cfg.get("provision_timeout_sec", 180) if timeout is None else timeout)
    time.sleep(initial_delay)
    deadline, last_err = time.time() + timeout, None
    while True:
        if _STOP:
            raise RuntimeError("stopped")
        cli = None
        try:
            cli = _vm_connect(cfg, index)
            if old_boot_id:
                rc, out, _ = exec_remote(cli, "cat /proc/sys/kernel/random/boot_id", 10)
                boot_id = out.strip()
                if rc != 0 or boot_id == old_boot_id:
                    with suppress(Exception):
                        cli.close()
                    last_err = "reboot_not_done"
                else:
                    return cli
            else:
                return cli
        except Exception as e:
            last_err = type(e).__name__
            if cli is not None:
                with suppress(Exception):
                    cli.close()
        if time.time() + 3.0 >= deadline:
            break
        time.sleep(3.0)
    raise RuntimeError(f"vm ssh reconnect timeout ({last_err or 'error'})")


VM_PROVISION_SH = """#!/bin/bash
set -euo pipefail
OLD_ID="$(cat /etc/machine-id 2>/dev/null || true)"
systemctl stop codex-router.service codex-router-lan.service >/dev/null 2>&1 || true
hostnamectl set-hostname @@HOSTNAME@@ >/dev/null
if command -v timedatectl >/dev/null 2>&1; then timedatectl set-timezone @@TIMEZONE@@ >/dev/null 2>&1 || true; fi
if [ -e /usr/share/zoneinfo/@@TIMEZONE@@ ]; then ln -sf /usr/share/zoneinfo/@@TIMEZONE@@ /etc/localtime; printf '%s\\n' @@TIMEZONE@@ > /etc/timezone; fi
if command -v locale-gen >/dev/null 2>&1; then locale-gen @@LOCALE@@ >/dev/null 2>&1 || true; fi
printf 'LANG=@@LOCALE@@\\nLC_ALL=\\n' > /etc/default/locale
if command -v localectl >/dev/null 2>&1; then localectl set-locale LANG=@@LOCALE@@ >/dev/null 2>&1 || true; fi
rm -f /etc/machine-id /var/lib/dbus/machine-id
systemd-machine-id-setup >/dev/null
mkdir -p /var/lib/dbus
ln -sf /etc/machine-id /var/lib/dbus/machine-id
NEW_ID="$(cat /etc/machine-id)"
[ "${#NEW_ID}" -eq 32 ]
[ -z "$OLD_ID" ] || [ "$NEW_ID" != "$OLD_ID" ]
rm -f /etc/ssh/ssh_host_*
ssh-keygen -A >/dev/null
D=/opt/codex-accounts/data
rm -rf "$D/openai-codex-accounts.json"* "$D/account-proxies.json" "$D/quota-cache.json" "$D/runtime-observability.json" "$D/usage" "$D/inference-activity"
mkdir -p "$D"
umask 077
base64 -d > "$D/openai-codex-accounts.json" <<'B64_ACCOUNTS'
@@ACCT_B64@@
B64_ACCOUNTS
base64 -d > "$D/account-proxies.json" <<'B64_PROXIES'
@@PROXY_B64@@
B64_PROXIES
base64 -d > "$D/quota-cache.json" <<'B64_QUOTA'
@@QUOTA_B64@@
B64_QUOTA
chown codex:codex "$D/openai-codex-accounts.json" "$D/account-proxies.json" "$D/quota-cache.json"
chmod 600 "$D/openai-codex-accounts.json" "$D/account-proxies.json" "$D/quota-cache.json"
rm -f /opt/codex-accounts/router.env /home/codex/codex-router.env
base64 -d > /opt/codex-accounts/router.env <<'B64_ROUTER_ENV'
@@ROUTER_ENV_B64@@
B64_ROUTER_ENV
chown root:root /opt/codex-accounts/router.env
chmod 600 /opt/codex-accounts/router.env
rm -f /opt/codex-accounts/state/router-status.json
mkdir -p /opt/codex-accounts/logs
find /opt/codex-accounts/logs -mindepth 1 -delete 2>/dev/null || true
rm -f /home/codex/vm-data.tar.gz /home/codex/codex-multi-auth.tar.gz /home/codex/identity.txt /home/codex/router-state.json /home/codex/vm_provision.sh /home/codex/router-lan-relay.py /home/codex/codex-router.env
rm -f /var/lib/systemd/random-seed
rm -rf /home/codex/.cache
find /tmp -mindepth 1 -maxdepth 1 -exec rm -rf -- {} + 2>/dev/null || true
find /var/tmp -mindepth 1 -maxdepth 1 -exec rm -rf -- {} + 2>/dev/null || true
find /var/log -type f -name '*.gz' -delete 2>/dev/null || true
find /var/log -type f -regextype posix-extended -regex '.*\\.[0-9]+' -delete 2>/dev/null || true
find /var/log -type f -exec truncate -s 0 -- {} + 2>/dev/null || true
journalctl --rotate >/dev/null 2>&1 || true
journalctl --vacuum-time=1s >/dev/null 2>&1 || true
systemctl enable codex-router.service codex-router-lan.service >/dev/null
for s in unattended-upgrades.service apt-daily.timer apt-daily-upgrade.timer fwupd.service fwupd-refresh.timer multipathd.service multipathd.socket motd-news.timer; do systemctl disable --now "$s" >/dev/null 2>&1 || true; done
HOSTKEYS="$(find /etc/ssh -maxdepth 1 -name 'ssh_host_*_key' 2>/dev/null | wc -l)"
[ "$HOSTKEYS" -ge 2 ]
sync
echo PROVISION_DONE
(sleep 1; reboot) >/dev/null 2>&1 &
exit 0
"""


def _b64_json(obj):
    return base64.b64encode((json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")).decode("ascii")


def _b64_text(text):
    return base64.b64encode(str(text).encode("utf-8")).decode("ascii")


def run_vm_provision(cli, index, payloads, proxy_url=None, timezone=None, locale=None):
    """Передаёт данные и скрипт через stdin (без временных файлов в госте),
    запускает провижининг и reboot; возвращает boot_id до перезагрузки."""
    rc, out, _ = exec_remote(cli, "cat /proc/sys/kernel/random/boot_id", 10)
    old_boot_id = out.strip() if rc == 0 else ""
    if timezone is None or locale is None:
        geo = detect_proxy_geo(proxy_url)
        timezone = timezone if timezone is not None else geo["timezone"]
        locale = locale if locale is not None else geo["locale"]
    if not isinstance(timezone, str) or not re.fullmatch(r"[A-Za-z0-9_+/-]+", timezone):
        timezone = "Etc/UTC"
    if not isinstance(locale, str) or not re.fullmatch(r"[A-Za-z0-9_.@-]+", locale):
        locale = "en_US.UTF-8"
    router_env = build_router_env(proxy_url or "", timezone, locale)
    script = (VM_PROVISION_SH
              .replace("@@HOSTNAME@@", f"codex-acc{index}")
              .replace("@@TIMEZONE@@", timezone)
              .replace("@@LOCALE@@", locale)
              .replace("@@ACCT_B64@@", _b64_json(payloads["openai-codex-accounts.json"]))
              .replace("@@PROXY_B64@@", _b64_json(payloads["account-proxies.json"]))
              .replace("@@QUOTA_B64@@", _b64_json(payloads["quota-cache.json"]))
              .replace("@@ROUTER_ENV_B64@@", _b64_text(router_env)))
    stdin, stdout, stderr = cli.exec_command("sudo bash -s", timeout=60)
    chan = stdout.channel
    try:
        chan.settimeout(120)
        stdin.write(script.encode("utf-8"))
        stdin.flush()
        with suppress(Exception):
            chan.shutdown_write()
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        rc = chan.recv_exit_status()
    except Exception as e:
        raise RuntimeError(f"provision script failed: {type(e).__name__}")
    if rc != 0 or "PROVISION_DONE" not in out:
        raise RuntimeError(f"provision script rc={rc}: {scrub_secrets((err or out).strip())[:160]}")
    return old_boot_id


def verify_vm(cli, cfg, index, email, proxy_url=None):
    """Проверяет hostname, machine-id, router.env, службы, router-status, данные и TCP порта."""
    vm, lower = cfg["vm"], email.strip().lower()
    rc, out, _ = exec_remote(cli, "hostname", 10)
    if rc != 0 or out.strip() != f"codex-acc{index}":
        raise RuntimeError(f"verify hostname failed: {scrub_secrets(out.strip())[:60]}")
    rc, out, _ = exec_remote(cli, "cat /etc/machine-id", 10)
    mid = out.strip().lower()
    norm = lambda v: re.sub(r"[^0-9a-f]", "", str(v or "").strip().lower())
    forbidden = norm(cfg.get("forbidden_machine_id"))
    if rc != 0 or not re.fullmatch(r"[0-9a-f]{32}", mid) or (forbidden and norm(mid) == forbidden):
        raise RuntimeError("verify machine-id failed")
    rc, out, _ = exec_remote(cli, "sudo stat -c '%a %u %g' /opt/codex-accounts/router.env 2>/dev/null", 10)
    parts = out.split()
    if (rc != 0 or len(parts) < 3 or parts[0].lstrip("0") != "600"
            or parts[1] != "0" or parts[2] != "0"):
        raise RuntimeError("verify router.env missing or permissions invalid")
    rc, out, _ = exec_remote(cli, "sudo cat /opt/codex-accounts/router.env 2>/dev/null", 10)
    if rc != 0:
        raise RuntimeError("verify router.env unreadable")
    env_map = parse_env_file(out)
    expected_hp = proxy_hostport(proxy_url) if proxy_url else None
    if proxy_url is not None and not expected_hp:
        raise RuntimeError("verify router.env expected proxy invalid")
    http_hp = proxy_hostport(env_map.get("HTTP_PROXY"))
    https_hp = proxy_hostport(env_map.get("HTTPS_PROXY"))
    if not http_hp or not https_hp or http_hp != https_hp or (expected_hp and http_hp != expected_hp):
        raise RuntimeError("verify router.env proxy mismatch")
    svc_deadline, svc_ok, svc_lines = time.time() + 25, False, []
    while True:
        if _STOP:
            raise RuntimeError("stopped")
        rc, out, _ = exec_remote(cli, "systemctl is-active codex-router.service codex-router-lan.service || true", 10)
        svc_lines = [x.strip() for x in out.splitlines() if x.strip()]
        if len(svc_lines) == 2 and all(x == "active" for x in svc_lines):
            svc_ok = True
            break
        if time.time() + 1.5 >= svc_deadline:
            break
        time.sleep(1.5)
    if not svc_ok:
        raise RuntimeError("verify router services not active: " + ",".join(svc_lines)[:40])
    status_cmd = ("sudo python3 -c 'import json; d=json.load(open(\"/opt/codex-accounts/state/router-status.json\")); "
                  "print(json.dumps({\"state\": d.get(\"state\"), \"lastError\": d.get(\"lastError\")}))' 2>/dev/null")
    deadline, status_ok, last_status = time.time() + 15, False, ""
    while True:
        rc, out, _ = exec_remote(cli, status_cmd, 10)
        if rc == 0 and out.strip():
            try:
                parsed = json.loads(out.strip().splitlines()[-1])
                last_status = f"state={parsed.get('state')} lastError={parsed.get('lastError')}"
                if parsed.get("state") == "running" and parsed.get("lastError") is None:
                    status_ok = True
                    break
            except Exception:
                last_status = "status parse error"
        if time.time() + 1.0 >= deadline:
            break
        time.sleep(1.0)
    if not status_ok:
        raise RuntimeError("verify router status failed: " + scrub_secrets(last_status)[:80])
    rc, out, _ = exec_remote(cli, "sudo cat /opt/codex-accounts/data/openai-codex-accounts.json", 10)
    try:
        acc_data = json.loads(out)
    except Exception:
        raise RuntimeError("verify accounts json unreadable")
    accounts = acc_data.get("accounts") if isinstance(acc_data, dict) else None
    if not isinstance(accounts, list) or len(accounts) != 1:
        raise RuntimeError("verify accounts count != 1")
    if str((accounts[0] if isinstance(accounts[0], dict) else {}).get("email") or "").strip().lower() != lower:
        raise RuntimeError("verify accounts email mismatch")
    rc, out, _ = exec_remote(cli, "sudo cat /opt/codex-accounts/data/account-proxies.json", 10)
    try:
        proxies_data = json.loads(out)
    except Exception:
        raise RuntimeError("verify proxies json unreadable")
    keys = [k for k in proxies_data if isinstance(k, str) and not k.startswith("_")] if isinstance(proxies_data, dict) else []
    if len(keys) != 1 or keys[0].strip().lower() != lower:
        raise RuntimeError("verify proxies bindings mismatch")
    rc, out, _ = exec_remote(cli, "sudo grep -rhoE '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,}' "
                                  "/opt/codex-accounts/data /home/codex 2>/dev/null || true", 20)
    found = {x.strip().lower() for x in out.splitlines() if x.strip()}
    if found - {lower}:
        raise RuntimeError("verify unexpected account email found in data")
    if found != {lower}:
        raise RuntimeError("verify candidate email not found in data")
    tcp_ok, last_err = False, None
    for attempt in range(5):
        if _STOP:
            raise RuntimeError("stopped")
        try:
            with socket.create_connection((str(vm["router_host"]), int(vm["router_port_base"]) + index), timeout=5):
                tcp_ok = True
            break
        except (OSError, OverflowError, ValueError) as e:
            last_err = type(e).__name__
            if attempt < 4:
                time.sleep(2)
    if not tcp_ok:
        raise RuntimeError(f"verify router tcp failed ({last_err or 'error'})")


# --- Шлюз и основной проход -------------------------------------------------

def _gateway_env():
    env = os.environ.copy()
    uid = os.getuid()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    return env


def update_gateway(cfg, email, index, vm_name):
    """Добавляет backend в конфиг шлюза (если ещё нет), перезапускает службу и
    требует, чтобы она стала active. Возвращает True, если backend был добавлен."""
    path = Path(cfg["gateway_config"]).expanduser()
    gateway = load_json(path, default=None)
    if not isinstance(gateway, dict):
        raise RuntimeError("gateway config missing or invalid")
    backends = gateway.get("backends")
    if not isinstance(backends, list):
        gateway["backends"], backends = [], []
    lower = email.strip().lower()
    expected_host = str(cfg["vm"]["router_host"])
    expected_port = int(cfg["vm"]["router_port_base"]) + index
    existing = None
    for backend in backends:
        if isinstance(backend, dict) and str(backend.get("email") or "").strip().lower() == lower:
            existing = backend
            break
    added = False
    if existing is not None:
        try:
            same = (str(existing.get("host") or "") == expected_host
                    and int(existing.get("port")) == expected_port)
        except (TypeError, ValueError):
            same = False
        if not same:
            raise RuntimeError("gateway backend host/port mismatch for existing email")
    else:
        slug = re.sub(r"[^a-z0-9]+", "", email.split("@")[0].split("+")[0].lower())[:12] or "acct"
        now_ms = int(time.time() * 1000)
        warmup_cfg = cfg.get("warmup") or {}
        new_backend = {"name": f"acc{index}-{slug}", "email": email,
                       "host": expected_host, "port": expected_port}
        if warmup_cfg.get("enabled", True):
            # Прогрев: кривая трафика и дневные бюджеты по дням (всё из конфига).
            days = int(warmup_cfg.get("days", 3))
            new_backend["warmup_started_at"] = now_ms
            new_backend["warmup_until"] = now_ms + days * 86_400_000
            new_backend["warmup_percents"] = list(
                warmup_cfg.get("day_percents", [15, 35, 70, 100]))
            new_backend["warmup_budgets"] = list(
                warmup_cfg.get("daily_budgets", [30, 80, 150]))
        else:
            warmup_hours = float(cfg.get("warmup_hours", 48))
            new_backend["warmup_until"] = now_ms + int(warmup_hours * 3600 * 1000)
        backends.append(new_backend)
        backends.sort(key=lambda b: int(b.get("port") or 0) if isinstance(b, dict) else 0)
        gateway["backends"] = backends
        added = True
    # Секция прогрева шлюза: время кулдауна и пути к квотам/пулу аккаунтов.
    warmup_cfg = cfg.get("warmup") or {}
    warmup_section = {
        "cooldown_minutes": warmup_cfg.get("cooldown_minutes", 30),
        "quota_cache": cfg.get("quota_cache",
                               "~/.codex/multi-auth/quota-cache.json"),
        "accounts_store": cfg.get("accounts_store",
                                  "~/.codex/multi-auth/openai-codex-accounts.json"),
    }
    section_changed = gateway.get("warmup") != warmup_section
    if section_changed:
        gateway["warmup"] = warmup_section
    if added or section_changed:
        atomic_write_json(path, gateway, 0o600)
    env = _gateway_env()
    try:
        res = subprocess.run(["systemctl", "--user", "restart", cfg["gateway_service"]],
                             timeout=20, env=env, capture_output=True, text=True)
    except Exception as e:
        raise RuntimeError(f"gateway restart failed: {type(e).__name__}")
    if res.returncode != 0:
        raise RuntimeError(f"gateway restart failed rc={res.returncode}")
    active = False
    for _ in range(12):
        time.sleep(0.5)
        try:
            chk = subprocess.run(["systemctl", "--user", "is-active", cfg["gateway_service"]],
                                 timeout=10, env=env, capture_output=True, text=True)
            if chk.stdout.strip() == "active":
                active = True
                break
        except Exception:
            pass
    if not active:
        raise RuntimeError("gateway service not active after restart")
    return added


def _index_collides(cfg, state, gateway, index, email_lower):
    base = int(cfg["vm"]["router_port_base"])
    backends = gateway.get("backends") if isinstance(gateway, dict) else None
    for b in backends if isinstance(backends, list) else []:
        if isinstance(b, dict):
            if str(b.get("email") or "").strip().lower() == email_lower:
                continue
            try:
                if int(b.get("port")) - base == index:
                    return True
            except (TypeError, ValueError):
                pass
    entries = state.get("accounts") if isinstance(state, dict) else None
    for key, entry in entries.items() if isinstance(entries, dict) else []:
        if isinstance(key, str) and key.strip().lower() == email_lower:
            continue
        if isinstance(entry, dict) and entry.get("index") == index:
            return True
    return False


def _process_candidate(cfg, cand, state, pool, gateway, proxy_data, quota_cache, dry_run):
    email, lower, account, sha = cand["email"], cand["email_lower"], cand["account"], cand["token_sha256"]
    entry = state["accounts"].setdefault(lower, {})
    if not isinstance(entry, dict):
        entry = {}
        state["accounts"][lower] = entry
    if entry.get("token_sha256") != sha:
        entry["invalid_attempts"] = 0
    cooldown = float(cfg["error_cooldown_sec"])

    def set_error(msg, extras=()):
        clean = scrub_secrets(msg, extras)[:200]
        log(f"error {email}: {clean}")
        if entry.get("token_sha256") != sha:
            entry["invalid_attempts"] = 0
        entry.update({"status": "error", "token_sha256": sha,
                      "next_retry_at": time.time() + cooldown,
                      "updated_at": time.time(), "error": clean})
        save_state(cfg, state)

    if dry_run:
        try:
            binding = ensure_account_proxy(cfg, email, dry_run=True)
        except Exception as e:
            log(f"dry-run: {email}: proxy error: {scrub_secrets(str(e))[:100]}")
            return
        idx = entry.get("index")
        if not (isinstance(idx, int) and not isinstance(idx, bool) and idx >= 0):
            idx = choose_vm_index(cfg, state, gateway, exclude_email=lower)
        vm_name = f"{cfg['vm']['name_prefix']}{idx}"
        port = int(cfg["vm"]["router_port_base"]) + idx
        if entry.get("vm_ready") is True:
            log(f"dry-run: would finalize gateway backend for {email} -> {vm_name} (port {port})")
        else:
            log(f"dry-run: would provision {email} -> {vm_name} (router port {port}, "
                f"ssh port {int(cfg['vm']['ssh_port_base']) + idx}, proxy {binding['hostport']})")
        return

    # VM уже создана и проверена, но шлюз не успели обновить/перезапустить.
    ready_idx = entry.get("index")
    if (entry.get("vm_ready") is True and isinstance(ready_idx, int)
            and not isinstance(ready_idx, bool) and ready_idx >= 0 and not _index_collides(
                cfg, state, gateway, ready_idx, lower)):
        vm_name = f"{cfg['vm']['name_prefix']}{ready_idx}"
        try:
            update_gateway(cfg, email, ready_idx, vm_name)
        except Exception as e:
            set_error(str(e), extras=(account.get("accessToken") or "",))
            return
        entry.update({"status": "ready", "gateway_ready": True, "token_sha256": sha,
                      "next_retry_at": 0, "updated_at": time.time(), "error": None,
                      "invalid_attempts": 0})
        save_state(cfg, state)
        log(f"configured existing {vm_name} for {email} (router port {int(cfg['vm']['router_port_base']) + ready_idx})")
        return

    binding = None
    try:
        binding = ensure_account_proxy(cfg, email, dry_run=False)
    except Exception as e:
        set_error(str(e))
        return
    if cfg.get("validate_account_token", True):
        status, detail = validate_token(cfg, account, binding["url"])
        if status == "invalid":
            prev_attempts = entry.get("invalid_attempts", 0)
            if isinstance(prev_attempts, bool):
                prev_attempts = 0
            try:
                prev_attempts = max(0, int(prev_attempts))
            except (TypeError, ValueError):
                prev_attempts = 0
            attempts = prev_attempts + 1
            nra = time.time() + invalid_token_backoff_sec(cfg, attempts)
            log(f"invalid token for {email} ({detail})")
            entry.update({"status": "invalid_token", "token_sha256": sha,
                          "invalid_attempts": attempts, "next_retry_at": nra,
                          "updated_at": time.time(), "error": detail or "invalid_token"})
            save_state(cfg, state)
            return
        if status == "valid":
            entry["invalid_attempts"] = 0
        if status != "valid":
            set_error(f"token validation failed: {detail}", extras=(binding.get("url") or "",))
            return
    geo = detect_proxy_geo(binding["url"])
    try:
        idx = None
        prev_idx = entry.get("index")
        if (isinstance(prev_idx, int) and not isinstance(prev_idx, bool) and prev_idx >= 0
                and not _index_collides(cfg, state, gateway, prev_idx, lower)):
            idx = prev_idx
        if idx is None:
            existing_vm_indices = list_existing_vm_indices(cfg)
            idx = choose_vm_index(cfg, state, gateway, existing_indices=existing_vm_indices,
                                  exclude_email=lower)
        vm_name = f"{cfg['vm']['name_prefix']}{idx}"
        rport, sport = int(cfg["vm"]["router_port_base"]) + idx, int(cfg["vm"]["ssh_port_base"]) + idx
        entry.update({"index": idx, "name": vm_name, "status": "provisioning", "vm_ready": False,
                      "gateway_ready": False, "token_sha256": sha, "next_retry_at": 0,
                      "updated_at": time.time(), "error": None, "invalid_attempts": 0})
        save_state(cfg, state)
        cli = new_cli = None
        try:
            ensure_vm_on_windows(cfg, idx, vm_name)
            cli = wait_for_vm_ssh(cfg, idx)
            payloads = build_payloads(account, binding["key"], binding["url"], pool, proxy_data, quota_cache)
            old_boot = run_vm_provision(cli, idx, payloads, proxy_url=binding["url"],
                                        timezone=geo["timezone"], locale=geo["locale"])
            with suppress(Exception):
                cli.close()
            cli = None
            new_cli = wait_for_vm_reconnect(cfg, idx, old_boot)
            verify_vm(new_cli, cfg, idx, email, proxy_url=binding["url"])
            with suppress(Exception):
                new_cli.close()
            new_cli = None
            entry.update({"vm_ready": True, "updated_at": time.time()})
            save_state(cfg, state)
            update_gateway(cfg, email, idx, vm_name)
            log(f"provisioned {email} -> {vm_name} router port {rport}")
            entry.update({"status": "ready", "gateway_ready": True, "token_sha256": sha,
                          "next_retry_at": 0, "updated_at": time.time(), "error": None,
                          "invalid_attempts": 0})
            save_state(cfg, state)
        except Exception as e:
            set_error(str(e), extras=(binding.get("url") or "", account.get("accessToken") or ""))
        finally:
            for client in (cli, new_cli):
                if client is not None:
                    with suppress(Exception):
                        client.close()
    except Exception as e:
        set_error(str(e), extras=(binding.get("url") or "", account.get("accessToken") or ""))


def _safe_load(path, default, label):
    try:
        return load_json(path, default=default)
    except Exception as e:
        log(f"warning: cannot read {label}: {scrub_secrets(str(e))[:100]}")
        return default


def run_pass(cfg, only_email=None, dry_run=False):
    """Один проход: обрабатывает кандидатов по одному, перечитывая состояние."""
    pool = load_json(cfg["accounts_store"], default=None)
    if pool is None:
        raise RuntimeError(f"accounts pool not found: {Path(cfg['accounts_store']).expanduser().name}")
    fallback = _safe_load(cfg["fallback_store"], {}, "fallback store")
    gateway = load_json(cfg["gateway_config"], default=None)
    if not isinstance(gateway, dict):
        raise RuntimeError("gateway config missing or invalid")
    proxy_data = _safe_load(cfg["account_proxies"], {}, "account-proxies")
    quota_cache = _safe_load(cfg["quota_cache"], {}, "quota-cache")
    proxy_data = proxy_data if isinstance(proxy_data, dict) else {}
    quota_cache = quota_cache if isinstance(quota_cache, dict) else {}
    try:
        state = load_state(cfg)
    except Exception as e:
        log(f"warning: cannot read state: {scrub_secrets(str(e))[:100]}")
        state = {"version": 1, "accounts": {}}
    attempted = set()
    while True:
        if _STOP:
            break
        try:
            fresh = load_json(cfg["gateway_config"], default=gateway)
            gateway = fresh if isinstance(fresh, dict) else gateway
            fresh = load_json(cfg["account_proxies"], default=proxy_data)
            proxy_data = fresh if isinstance(fresh, dict) else proxy_data
        except Exception:
            pass
        candidates = [c for c in collect_candidates(cfg, pool, fallback, gateway, state, now=time.time(), only_email=only_email)
                      if c["email_lower"] not in attempted]
        if not candidates:
            break
        cand = candidates[0]
        attempted.add(cand["email_lower"])
        try:
            _process_candidate(cfg, cand, state, pool, gateway, proxy_data, quota_cache, dry_run)
        except Exception as e:
            clean = scrub_secrets(str(e))[:200]
            log(f"error {cand['email']}: {clean}")
            if not dry_run:
                err_entry = state["accounts"].setdefault(cand["email_lower"], {})
                if not isinstance(err_entry, dict):
                    err_entry = {}
                    state["accounts"][cand["email_lower"]] = err_entry
                if err_entry.get("token_sha256") != cand["token_sha256"]:
                    err_entry["invalid_attempts"] = 0
                err_entry.update({
                    "status": "error", "token_sha256": cand["token_sha256"],
                    "next_retry_at": time.time() + float(cfg["error_cooldown_sec"]),
                    "updated_at": time.time(), "error": clean})
                save_state(cfg, state)


# --- CLI --------------------------------------------------------------------

def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog="vm-sync.py", description="Sync new Codex accounts to per-account Windows VMs.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--once", action="store_true", help="run one pass and exit")
    group.add_argument("--loop", action="store_true", help="run forever (default)")
    parser.add_argument("--email", default=None, help="process only this email")
    parser.add_argument("--dry-run", action="store_true", help="log planned actions without touching Windows/VM/gateway")
    return parser.parse_args(argv)


def _handle_signal(_signum, _frame):
    global _STOP
    _STOP = True


def main(argv=None):
    args = parse_args(argv)
    try:
        cfg = load_config()
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"config error: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    lock_fd = acquire_lock(cfg)
    if lock_fd is None:
        return 0
    try:
        init_logging(cfg)
        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)
        if args.once:
            try:
                run_pass(cfg, only_email=args.email, dry_run=args.dry_run)
                return 0
            except Exception as e:
                log(f"pass error: {scrub_secrets(str(e))[:200]}")
                return 1
        while not _STOP:
            try:
                run_pass(cfg, only_email=args.email, dry_run=args.dry_run)
            except Exception as e:
                log(f"pass error: {scrub_secrets(str(e))[:200]}")
            if _STOP:
                break
            end = time.time() + max(0.2, float(cfg.get("poll_interval_sec", 8)))
            while not _STOP and time.time() < end:
                time.sleep(min(0.5, max(0.0, end - time.time())))
        return 0
    finally:
        with suppress(Exception):
            os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())
