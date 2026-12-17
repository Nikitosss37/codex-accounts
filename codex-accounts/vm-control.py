#!/usr/bin/env python3
"""Управление паузой VM на втором ПК (Windows) для Codex Accounts.

pause  — создать pause.flag (keepalive выключит/не будет запускать VM);
resume — удалить pause.flag (keepalive поднимет все VM);
status — вернуть JSON {"paused": true|false}.

Конфиг берётся из CODEX_VM_SYNC_CONFIG или ~/.config/codex-multi-auth/vm-sync.json
(используются поля windows.* и необязательное pause_flag).
"""
import argparse
import base64
import json
import os
import sys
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
    return {
        "host": win["host"].strip(),
        "port": int(win.get("port") or 22),
        "user": win["user"].strip(),
        "key": str(Path(win["key"]).expanduser()),
        "pause_flag": flag.strip(),
    }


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
    ps = (f"$flag={win_quote(cfg['pause_flag'])}\n"
          "Write-Output ('PAUSED=' + $(if (Test-Path $flag) { '1' } else { '0' }))")
    out = run_windows_ps(cfg, ps)
    paused = any(line.strip() == "PAUSED=1" for line in out.splitlines())
    return {"paused": paused}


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
            set_paused(cfg, False)
            print("VM resume requested")
        return 0
    except Exception as e:
        print(f"vm-control error: {str(e)[:200]}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
