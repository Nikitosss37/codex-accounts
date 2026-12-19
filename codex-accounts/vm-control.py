#!/usr/bin/env python3
"""Управление паузой VM на втором ПК (Windows) для Codex Accounts.

pause  — создать pause.flag (keepalive выключит/не будет запускать VM);
resume — удалить pause.flag (keepalive поднимет все VM); если второй ПК
         выключен — сначала разбудить его Wake-on-LAN (windows.wol_mac);
status — вернуть JSON {"paused": true|false, "pc_online": true|false}.

Конфиг берётся из CODEX_VM_SYNC_CONFIG или ~/.config/codex-multi-auth/vm-sync.json
(используются поля windows.* и необязательное pause_flag).
"""
import argparse
import base64
import json
import os
import socket
import sys
import time
from pathlib import Path

DEFAULT_CONFIG = "~/.config/codex-multi-auth/vm-sync.json"
DEFAULT_PAUSE_FLAG = "C:/Users/Public/CodexVMSwitch/state/pause.flag"


def load_config():
    env = os.environ.get("CODEX_VM_SYNC_CONFIG")
    path = Path(env).expanduser() if env else Path(DEFAULT_CONFIG).expanduser()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as e:
        raise SystemExit(f"vm-control: cannot read config {path}: {type(e).__name__}")
    win = data.get("windows") if isinstance(data, dict) else None
    if not isinstance(win, dict):
        raise SystemExit("vm-control: config has no windows section")
    for key in ("host", "user", "key"):
        if not isinstance(win.get(key), str) or not win[key].strip():
            raise SystemExit(f"vm-control: missing windows.{key}")
    flag = data.get("pause_flag")
    if not isinstance(flag, str) or not flag.strip():
        flag = DEFAULT_PAUSE_FLAG
    wol_mac = win.get("wol_mac")
    if not isinstance(wol_mac, str) or not wol_mac.strip():
        wol_mac = None
    try:
        wol_wait = int(win.get("wol_wait_sec") or 240)
    except (TypeError, ValueError):
        wol_wait = 240
    return {
        "host": win["host"].strip(),
        "port": int(win.get("port") or 22),
        "user": win["user"].strip(),
        "key": str(Path(win["key"]).expanduser()),
        "pause_flag": flag.strip(),
        "wol_mac": wol_mac,
        "wol_wait_sec": max(30, wol_wait),
        "config_path": str(path),
    }


def tcp_reachable(host, port, timeout=2.0):
    """Быстрая проверка: открыт ли TCP-порт на втором ПК."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def send_wol(mac, host_ip):
    """Отправляет magic packet на широковещательные адреса подсети."""
    cleaned = mac.replace(":", "").replace("-", "").replace(".", "").strip()
    try:
        mac_bytes = bytes.fromhex(cleaned)
    except ValueError as e:
        raise RuntimeError(f"некорректный MAC-адрес '{mac}'") from e
    if len(mac_bytes) != 6:
        raise RuntimeError(f"некорректный MAC-адрес '{mac}'")
    packet = b"\xff" * 6 + mac_bytes * 16
    addrs = ["255.255.255.255"]
    parts = str(host_ip).split(".")
    if len(parts) == 4:
        addrs.append(".".join(parts[:3]) + ".255")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        for _ in range(3):
            for addr in addrs:
                for port in (9, 7):
                    try:
                        sock.sendto(packet, (addr, port))
                    except OSError:
                        pass
            time.sleep(0.3)
    finally:
        sock.close()


def ensure_pc_on(cfg):
    """Если второй ПК выключен — разбудить его и дождаться, пока он ответит."""
    if tcp_reachable(cfg["host"], cfg["port"], timeout=2):
        return
    mac = cfg.get("wol_mac")
    if not mac:
        raise RuntimeError(
            "второй ПК выключен, а MAC для Wake-on-LAN не настроен "
            f"(добавьте windows.wol_mac в {cfg['config_path']})"
        )
    print(f"Второй ПК выключен — отправляю Wake-on-LAN ({mac})…", flush=True)
    send_wol(mac, cfg["host"])
    deadline = time.time() + cfg["wol_wait_sec"]
    started = time.time()
    last_report = 0
    while time.time() < deadline:
        time.sleep(5)
        if tcp_reachable(cfg["host"], cfg["port"], timeout=3):
            print(f"Второй ПК включился за {int(time.time() - started)} с", flush=True)
            return
        elapsed = int(time.time() - started)
        if elapsed - last_report >= 10:
            last_report = elapsed
            print(f"Жду включения второго ПК… прошло {elapsed} с", flush=True)
    raise RuntimeError(
        f"второй ПК не включился за {cfg['wol_wait_sec']} с — "
        "проверьте, что Wake-on-LAN разрешён в BIOS второго ПК"
    )


def win_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def run_windows_ps(cfg, ps, timeout=25):
    try:
        import paramiko
    except Exception:
        raise SystemExit("vm-control: python module paramiko is required")
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        cli.connect(cfg["host"], port=cfg["port"], username=cfg["user"],
                    key_filename=cfg["key"], timeout=10, banner_timeout=10,
                    auth_timeout=10, look_for_keys=False, allow_agent=False)
        pre = "[Console]::OutputEncoding=[Text.Encoding]::UTF8; $OutputEncoding=[Text.Encoding]::UTF8;\n"
        enc = base64.b64encode((pre + ps).encode("utf-16le")).decode("ascii")
        _, stdout, stderr = cli.exec_command(
            f"powershell -NoProfile -EncodedCommand {enc}", timeout=timeout)
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        rc = stdout.channel.recv_exit_status()
        if rc != 0:
            msg = (err or out).strip().splitlines()[0] if (err or out).strip() else f"rc={rc}"
            raise RuntimeError(msg[:200])
        return out
    finally:
        try:
            cli.close()
        except Exception:
            pass


def status(cfg):
    if not tcp_reachable(cfg["host"], cfg["port"], timeout=2):
        return {"paused": None, "pc_online": False}
    ps = (f"$flag={win_quote(cfg['pause_flag'])}\n"
          "Write-Output ('PAUSED=' + $(if (Test-Path $flag) { '1' } else { '0' }))")
    out = run_windows_ps(cfg, ps)
    paused = any(line.strip() == "PAUSED=1" for line in out.splitlines())
    return {"paused": paused, "pc_online": True}


def set_paused(cfg, paused):
    flag = win_quote(cfg["pause_flag"])
    if paused:
        ps = (f"$flag={flag}\n"
              "New-Item -ItemType Directory -Force -Path (Split-Path -Parent $flag) | Out-Null\n"
              "if (-not (Test-Path $flag)) { Set-Content -Path $flag -Value (Get-Date -Format o) -Encoding ascii }\n"
              "Write-Output ('PAUSED=' + $(if (Test-Path $flag) { '1' } else { '0' }))")
    else:
        ps = (f"$flag={flag}\n"
              "Remove-Item -Path $flag -Force -ErrorAction SilentlyContinue\n"
              "Write-Output ('PAUSED=' + $(if (Test-Path $flag) { '1' } else { '0' }))")
    out = run_windows_ps(cfg, ps)
    still_paused = any(line.strip() == "PAUSED=1" for line in out.splitlines())
    if still_paused == bool(paused):
        return {"paused": bool(paused)}
    raise RuntimeError("pause flag state did not change")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Control Codex VM pause mode on the Windows host")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--pause", action="store_true", help="pause VMs (for gaming)")
    g.add_argument("--resume", action="store_true", help="resume VMs (for Codex)")
    g.add_argument("--status", action="store_true", help="print JSON with paused state")
    args = ap.parse_args(argv)
    cfg = load_config()
    try:
        if args.status:
            print(json.dumps(status(cfg), ensure_ascii=False))
        elif args.pause:
            set_paused(cfg, True)
            print("VM pause requested")
        else:
            ensure_pc_on(cfg)
            print("Второй ПК на связи — снимаю паузу с VM…", flush=True)
            set_paused(cfg, False)
            print("VM resume requested")
        return 0
    except Exception as e:
        print(f"vm-control error: {str(e)[:200]}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
