#!/usr/bin/env python3
"""Manage Codex MCP servers (registry -> config.toml) and restart Codex on changes."""
import base64, hashlib, json, math, os, queue, re, shutil, signal, subprocess, sys, tempfile, threading, time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse
try:
    import tomllib
except Exception:  # Python < 3.11
    tomllib = None
START_MARKER = "# >>> codex-accounts managed MCP servers >>>"
END_MARKER = "# <<< codex-accounts managed MCP servers <<<"
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
TARGET_MARKERS = ("/ChatGPT", "chatgpt-26.1209", "/usr/lib/chatgpt/")
SKIP_BASENAMES = {"python", "python3", "bash", "sh", "dash", "zsh", "fish"}
LOG_MAX_BYTES = 1024 * 1024
MAX_STDOUT_LINE = 1024 * 1024
LINE_TOO_LONG = "\x00MCP_LINE_TOO_LONG\x00"
STATE_NAME, LOG_NAME = "mcp-sync-state.json", "mcp-sync.log"
HTTP_TEST_DETAIL = "HTTP MCP настроен; подключение выполняет Codex"
class ManageError(Exception):
    """Expected user-facing error; messages never contain credentials."""
def _abs_path(value):
    return Path(os.path.abspath(os.path.expanduser(str(value))))
def get_home():
    return _abs_path(os.environ.get("HOME") or "~")
def _env_path(name, default_path):
    raw = os.environ.get(name)
    return _abs_path(raw) if raw else _abs_path(default_path)
def get_paths():
    home = get_home()
    state_dir = _env_path("CODEX_MCP_STATE_DIR", home / ".local/state/codex-accounts")
    return SimpleNamespace(
        registry=_env_path("CODEX_MCP_SERVERS_CONFIG", home / ".config/codex-accounts/mcp-servers.json"),
        config=_env_path("CODEX_CONFIG_TOML", home / ".codex/config.toml"),
        auth=_env_path("CODEX_AUTH_JSON", home / ".codex/auth.json"),
        state_dir=state_dir, state=state_dir / STATE_NAME, log=state_dir / LOG_NAME,
        launcher=_env_path("CODEX_APP_LAUNCHER", home / ".local/bin/chatgpt"))
def now_utc():
    dt = datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"
def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
def scrub_text(text, secrets):
    result = str(text or "")
    for secret in sorted({str(s) for s in (secrets or []) if isinstance(s, str) and s}, key=len, reverse=True):
        result = result.replace(secret, "***")
    return result

# Registry and TOML rendering
def _req_str(obj, key, name):
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ManageError(f"registry: server {name} field {key} must be a non-empty string")
    return value
def _opt_str(obj, key, name):
    if key not in obj or obj[key] is None:
        return None
    value = obj[key]
    if not isinstance(value, str):
        raise ManageError(f"registry: server {name} field {key} must be a string")
    return value if value.strip() else None
def _opt_timeout(obj, key, name):
    if key not in obj or obj[key] is None:
        return None
    value = obj[key]
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value < 0):
        raise ManageError(f"registry: server {name} field {key} must be a non-negative number")
    return value
def _str_dict(value, key, name):
    if not isinstance(value, dict):
        raise ManageError(f"registry: server {name} field {key} must be an object")
    out = {}
    for k, v in value.items():
        if not isinstance(k, str) or not k:
            raise ManageError(f"registry: server {name} field {key} has invalid key")
        if not isinstance(v, str):
            raise ManageError(f"registry: server {name} field {key} values must be strings")
        out[k] = v
    return out
def collect_secrets(data):
    secrets = []
    if not isinstance(data, dict) or not isinstance(data.get("servers"), list): return secrets
    for item in data["servers"]:
        if not isinstance(item, dict): continue
        for key in ("gmail_app_password", "gmail_proxy_url", "gmail_email"):
            if isinstance(item.get(key), str) and item[key]: secrets.append(item[key])
        for key in ("env", "http_headers"):
            mapping = item.get(key)
            if isinstance(mapping, dict):
                secrets.extend(v for v in mapping.values() if isinstance(v, str) and v)
    return secrets
def parse_registry_data(data, registry_path):
    if not isinstance(data, dict): raise ManageError("registry: root must be a JSON object")
    version = data.get("version", 1)
    if version is None: version = 1
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise ManageError("registry: unsupported version (expected 1)")
    raw_servers = data.get("servers", [])
    if raw_servers is None: raw_servers = []
    if not isinstance(raw_servers, list): raise ManageError("registry: servers must be an array")
    servers, seen = [], set()
    for index, item in enumerate(raw_servers, 1):
        if not isinstance(item, dict): raise ManageError(f"registry: server #{index} must be an object")
        name = item.get("name")
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            raise ManageError(f"registry: server #{index} has invalid name")
        if name in seen: raise ManageError(f"registry: duplicate server name {name}")
        seen.add(name)
        kind = item.get("kind")
        if kind not in ("gmail", "stdio", "http"): raise ManageError(f"registry: server {name} has invalid kind")
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool): raise ManageError(f"registry: server {name} field enabled must be boolean")
        entry = {"name": name, "kind": kind, "enabled": enabled}
        if kind == "gmail":
            _req_str(item, "gmail_email", name); _req_str(item, "gmail_app_password", name)
            _opt_str(item, "gmail_proxy_url", name)
            timeout = _opt_timeout(item, "startup_timeout_sec", name)
            entry["startup_timeout_sec"] = 20 if timeout is None else timeout
        elif kind == "stdio":
            entry["command"] = _req_str(item, "command", name)
            args = item.get("args", [])
            if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                raise ManageError(f"registry: server {name} field args must be a list of strings")
            entry["args"] = list(args)
            if item.get("env") is not None: entry["env"] = _str_dict(item["env"], "env", name)
            entry["cwd"] = _opt_str(item, "cwd", name)
            entry["startup_timeout_sec"] = _opt_timeout(item, "startup_timeout_sec", name)
            entry["tool_timeout_sec"] = _opt_timeout(item, "tool_timeout_sec", name)
        else:
            url = _req_str(item, "url", name); parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ManageError(f"registry: server {name} has invalid url (http/https required)")
            entry["url"] = url
            entry["bearer_token_env_var"] = _opt_str(item, "bearer_token_env_var", name)
            headers = (_str_dict(item["http_headers"], "http_headers", name)
                       if item.get("http_headers") is not None else None)
            if headers:
                raise ManageError(f"registry: server {name} http_headers не поддерживаются — токены/заголовки не пишутся в config.toml; используйте bearer_token_env_var")
            entry["http_headers"] = None
            entry["tool_timeout_sec"] = _opt_timeout(item, "tool_timeout_sec", name)
        servers.append(entry)
    return servers
def load_registry_with_secrets(registry_path):
    path = Path(registry_path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return [], []
    except OSError as exc:
        raise ManageError(f"cannot read registry: {exc.strerror or type(exc).__name__}")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ManageError("registry: invalid JSON")
    secrets = collect_secrets(data)
    return parse_registry_data(data, path), secrets
def load_registry(registry_path):
    return load_registry_with_secrets(registry_path)[0]
def _python_works(candidate):
    try:
        proc = subprocess.run([candidate, "-c", "import sys"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        return proc.returncode == 0
    except Exception:
        return False

def resolve_python():
    home = get_home()
    candidates = [os.environ.get("CODEX_PYTHON"), str(home / ".local/bin/python3"),
                  "/opt/homebrew/bin/python3", "/usr/local/bin/python3",
                  "python3", "python", "py", sys.executable]
    seen = set()
    for cand in candidates:
        if not isinstance(cand, str) or not cand.strip():
            continue
        resolved = shutil.which(cand) if os.sep not in cand and (os.altsep is None or os.altsep not in cand) else cand
        if not resolved:
            continue
        key = os.path.abspath(resolved) if os.path.exists(resolved) else resolved
        if key in seen:
            continue
        seen.add(key)
        if os.name == "nt" and cand == "py":
            if _python_works(cand):
                return cand
            continue
        if Path(resolved).is_file() and _python_works(resolved):
            return resolved
    return "py" if os.name == "nt" and shutil.which("py") else "python3"

def service_path(existing=""):
    dirs = []
    home = get_home()
    if os.name != "nt":
        for d in (home / ".local/node/bin", home / ".local/npm/bin", home / ".local/bin",
                  Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
            dirs.append(str(d))
    for d in str(existing or "").split(os.pathsep):
        if d:
            dirs.append(d)
    out = []
    for d in dirs:
        if d not in out:
            out.append(d)
    return os.pathsep.join(out)

def wrapper_command(registry_path, name):
    return resolve_python(), [str(Path(__file__).resolve()), "run", "--config", str(_abs_path(registry_path)), name]

def gmail_command(registry_path, name):
    python_bin = resolve_python()
    sibling = Path(__file__).resolve().parent / "mcp-gmail-server.py"
    return python_bin, [str(sibling), "--config", str(_abs_path(registry_path)), "--name", name]
def _toml_str(value):
    return json.dumps(value, ensure_ascii=False)
def _toml_key(key):
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else _toml_str(key)
def _toml_num(value):
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else repr(float(value))
def _toml_array(values):
    return "[" + ", ".join(_toml_str(v) for v in values) + "]"
def _toml_inline_table(mapping):
    if not mapping:
        return "{}"
    return "{ " + ", ".join(f"{_toml_key(k)} = {_toml_str(mapping[k])}" for k in sorted(mapping)) + " }"
def render_entry(entry, registry_path):
    name, kind = entry["name"], entry["kind"]
    lines, env = [f"[mcp_servers.{name}]"], None
    if kind in ("gmail", "stdio"):
        command, args = wrapper_command(registry_path, name)
        lines += [f"command = {_toml_str(command)}", f"args = {_toml_array(args)}"]
        timeout = entry.get("startup_timeout_sec")
        if kind == "gmail" and timeout is None:
            timeout = 20
        if timeout is not None:
            lines.append(f"startup_timeout_sec = {_toml_num(timeout)}")
        if entry.get("tool_timeout_sec") is not None:
            lines.append(f"tool_timeout_sec = {_toml_num(entry['tool_timeout_sec'])}")
    else:
        lines.append(f"url = {_toml_str(entry['url'])}")
        if entry.get("bearer_token_env_var") is not None:
            lines.append(f"bearer_token_env_var = {_toml_str(entry['bearer_token_env_var'])}")
        if entry.get("tool_timeout_sec") is not None:
            lines.append(f"tool_timeout_sec = {_toml_num(entry['tool_timeout_sec'])}")
    lines.append(f"enabled = {'true' if entry['enabled'] else 'false'}")
    return "\n".join(lines)
def render_managed_block(servers, registry_path):
    chunks = [render_entry(entry, registry_path) for entry in servers]
    body = ("\n\n".join(chunks) + "\n") if chunks else ""
    return f"{START_MARKER}\n{body}{END_MARKER}\n"
def marker_status(data):
    starts, ends, offset = [], [], 0
    for index, line in enumerate(data.splitlines(keepends=True)):
        end = offset + len(line); marker = line.rstrip(b"\r\n").strip()
        if marker == START_MARKER.encode(): starts.append((index, offset, end))
        elif marker == END_MARKER.encode(): ends.append((index, offset, end))
        offset = end
    if not starts and not ends: return "none", None
    if len(starts) == 1 and len(ends) == 1 and starts[0][0] < ends[0][0]:
        return "ok", (starts[0][1], ends[0][2])
    return "mismatch", None
_HEADER_EXACT_RE = re.compile(r"""^\s*\[\s*mcp_servers\s*\.\s*(?:"([^"]+)"|'([^']+)'|([A-Za-z0-9_-]+))\s*\]\s*(?:#.*)?$""")
_HEADER_SUB_RE = re.compile(r"""^\s*\[\s*mcp_servers\s*\.\s*(?:"([^"]+)"|'([^']+)'|([A-Za-z0-9_-]+))\s*\.""")
def _header_name(match):
    return next((g for g in match.groups() if g is not None), None)
def check_collisions(outside, managed_names):
    if tomllib is not None:
        try:
            doc = tomllib.loads(outside.decode("utf-8"))
        except Exception:
            doc = None
        if isinstance(doc, dict):
            ms = doc.get("mcp_servers")
            if isinstance(ms, dict):
                for name in managed_names:
                    if name in ms:
                        raise ManageError(f"unmanaged collision: mcp_servers.{name} already exists in config.toml")
    for line in outside.decode("utf-8", "replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _HEADER_EXACT_RE.match(stripped) or _HEADER_SUB_RE.match(stripped)
        if match and _header_name(match) in managed_names:
            raise ManageError(f"unmanaged collision: [mcp_servers.{_header_name(match)}] already exists in config.toml")
        dotted = re.match(r"^mcp_servers\s*\.\s*(?:\"([^\"]+)\"|'([^']+)'|([A-Za-z0-9_-]+))\b", stripped)
        if dotted:
            found = next((g for g in dotted.groups() if g is not None), None)
            if found in managed_names:
                raise ManageError(f"unmanaged collision: mcp_servers.{found} already exists in config.toml")
        if re.match(r"^mcp_servers\s*=", stripped) and any(n in stripped for n in managed_names):
            raise ManageError("unmanaged collision: inline mcp_servers table already exists in config.toml")
def validate_managed_config(data, servers):
    status, bounds = marker_status(data)
    if status != "ok": raise ManageError("config validation: managed block is missing or invalid")
    expected, base_counts, sub_counts = {e["name"] for e in servers}, {}, {}
    for line in data[bounds[0]:bounds[1]].decode("utf-8", "replace").splitlines():
        stripped = line.strip()
        if not stripped.startswith("["): continue
        match = _HEADER_EXACT_RE.match(stripped)
        target = base_counts if match else sub_counts
        if not match: match = _HEADER_SUB_RE.match(stripped)
        if match:
            found = _header_name(match)
            target[found] = target.get(found, 0) + 1
    if (set(base_counts) != expected or any(c != 1 for c in base_counts.values())
            or any(n not in expected or c > 1 for n, c in sub_counts.items())):
        raise ManageError("config validation: managed tables are missing or duplicated")
def build_config_bytes(existing, servers, registry_path):
    block = render_managed_block(servers, registry_path).encode("utf-8")
    names = {entry["name"] for entry in servers}
    if existing is None:
        validate_managed_config(block, servers); return block
    status, bounds = marker_status(existing)
    if status == "mismatch": raise ManageError("invalid managed block markers in config.toml")
    if status == "ok":
        prefix, suffix = existing[:bounds[0]], existing[bounds[1]:]
        check_collisions(prefix + suffix, names)
        new_data = prefix + block + suffix
    else:
        check_collisions(existing, names)
        new_data = existing + (b"\n" if existing and not existing.endswith(b"\n") else b"") + block
    result = existing if new_data == existing else new_data
    validate_managed_config(result, servers)
    if tomllib is not None:
        try:
            parsed = tomllib.loads(result.decode("utf-8"))
            ms = parsed.get("mcp_servers") if isinstance(parsed, dict) else None
            if ms is None:
                ms = {}
            if not isinstance(ms, dict):
                raise ValueError("mcp_servers is not a table")
            for entry in servers:
                if entry["name"] not in ms:
                    raise ValueError(f"missing managed server {entry['name']}")
        except ManageError:
            raise
        except Exception as exc:
            raise ManageError(f"config validation failed: {exc}")
    return result
# Atomic files, state, logging
def ensure_dir(path, mode=0o700, force_mode=False):
    path, missing, current = Path(path), [], Path(path)
    while not current.exists():
        missing.append(current)
        if current.parent == current: break
        current = current.parent
    path.mkdir(parents=True, exist_ok=True)
    for directory in reversed(missing):
        try: os.chmod(directory, mode)
        except OSError: pass
    if force_mode:
        try: os.chmod(path, mode)
        except OSError: pass
def atomic_write_bytes(path, data, mode=0o600, create_dirs=True):
    path = Path(path)
    if create_dirs: ensure_dir(path.parent, 0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data); handle.flush(); os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        try: os.chmod(path, mode)
        except OSError: pass
        try:
            dfd = os.open(str(path.parent), os.O_RDONLY)
            try: os.fsync(dfd)
            finally: os.close(dfd)
        except OSError: pass
    except Exception:
        try: tmp_path.unlink()
        except OSError: pass
        raise
def validate_with_codex(names, paths):
    codex = get_home() / ".local/node/bin/codex"
    if not names or not codex.is_file() or not os.access(codex, os.X_OK): return
    deadline = time.monotonic() + 5.0
    for name in names:
        remaining = deadline - time.monotonic()
        if remaining <= 0: break
        try:
            subprocess.run([str(codex), "mcp", "get", name, "--json"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=min(2.0, remaining), check=False)
        except Exception: continue
def cmd_apply():
    secrets = []
    try:
        paths = get_paths()
        servers, secrets = load_registry_with_secrets(paths.registry)
        try: existing = paths.config.read_bytes()
        except FileNotFoundError: existing = None
        except OSError as exc: raise ManageError(f"cannot read config: {exc.strerror or type(exc).__name__}")
        new_data = build_config_bytes(existing, servers, paths.registry)
        if existing != new_data: atomic_write_bytes(paths.config, new_data, 0o600)
        else:
            try: os.chmod(paths.config, 0o600)
            except OSError: pass
        return {"ok": True, "count": len(servers), "config": str(paths.config)}
    except Exception as exc:
        return {"ok": False, "error": scrub_text(str(exc) or type(exc).__name__, secrets)}

# MCP test client
def _stop_process(proc):
    try:
        if proc.stdin: proc.stdin.close()
    except Exception: pass
    if proc.poll() is not None: return
    if os.name == "nt":
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
            return
        except Exception:
            try: proc.kill()
            except Exception: pass
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try: os.killpg(proc.pid, sig)
        except OSError:
            try: proc.send_signal(sig)
            except OSError: pass
        try: proc.wait(timeout=1.0); return
        except subprocess.TimeoutExpired: continue
def _run_stdio_test(kind, command, args, env, cwd):
    try:
        proc = subprocess.Popen([command] + list(args), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env, cwd=cwd, start_new_session=(os.name != "nt"))
    except OSError as exc:
        raise ManageError(f"failed to start server: {exc.strerror or type(exc).__name__}")
    out_queue, stderr_data, stderr_lock = queue.Queue(), {"text": ""}, threading.Lock()
    def read_stdout():
        try:
            while True:
                raw = proc.stdout.readline(MAX_STDOUT_LINE + 1)
                if not raw: break
                if len(raw) > MAX_STDOUT_LINE:
                    out_queue.put(LINE_TOO_LONG); return
                out_queue.put(raw.decode("utf-8", "replace"))
        except Exception: pass
        finally: out_queue.put(None)
    def read_stderr():
        try:
            while True:
                chunk = proc.stderr.read(4096)
                if not chunk: break
                with stderr_lock:
                    stderr_data["text"] = (stderr_data["text"] + chunk.decode("utf-8", "replace"))[-8000:]
        except Exception: pass
    threading.Thread(target=read_stdout, daemon=True).start()
    threading.Thread(target=read_stderr, daemon=True).start()
    def stderr_tail():
        time.sleep(0.05)
        with stderr_lock: text = stderr_data["text"].strip()
        return f" (stderr: {text.splitlines()[-1][:400]})" if text else ""
    def send(payload):
        try:
            proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            proc.stdin.flush()
        except Exception as exc:
            raise ManageError(f"failed to send request: {type(exc).__name__}{stderr_tail()}")
    def wait_response(request_id, timeout=15.0):
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0: raise ManageError(f"timeout waiting for response id {request_id}{stderr_tail()}")
            try: line = out_queue.get(timeout=remaining)
            except queue.Empty: raise ManageError(f"timeout waiting for response id {request_id}{stderr_tail()}")
            if line is None: raise ManageError(f"server closed stdout before response id {request_id}{stderr_tail()}")
            if line == LINE_TOO_LONG: raise ManageError(f"MCP response line too long for request id {request_id}")
            try: message = json.loads(line.strip())
            except json.JSONDecodeError: continue
            if not isinstance(message, dict) or message.get("id") != request_id: continue
            if "error" in message:
                error = message.get("error")
                detail = error.get("message") if isinstance(error, dict) else error
                raise ManageError(f"JSON-RPC error id {request_id}: {detail}")
            if "result" not in message: raise ManageError(f"JSON-RPC response id {request_id} has no result")
            return message["result"]
    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "codex-mcp-manage", "version": "1.0"}}})
        wait_response(1, 15.0)
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        result = wait_response(2, 15.0)
        if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
            raise ManageError("tools/list: response has no tools array")
        tools = [i["name"] for i in result["tools"] if isinstance(i, dict) and isinstance(i.get("name"), str)]
        if kind == "gmail":
            send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "gmail_status", "arguments": {}}})
            call_result = wait_response(3, 15.0)
            if not isinstance(call_result, dict): raise ManageError("gmail_status: invalid result")
            if call_result.get("isError", False):
                texts = [str(c.get("text", "")) for c in (call_result.get("content") or [])
                         if isinstance(c, dict) and c.get("type") == "text"]
                detail_err = " ".join(t for t in texts if t)[:300]
                raise ManageError("gmail_status error: " + (detail_err or "isError=true"))
            detail = f"Gmail MCP ответил; инструментов: {len(tools)}"
        else: detail = f"MCP ответил; инструментов: {len(tools)}"
        return tools, detail
    finally:
        _stop_process(proc)
def cmd_test(name):
    name, secrets = name if isinstance(name, str) else "", []
    try:
        paths = get_paths()
        if not paths.registry.exists():
            return {"ok": False, "name": name, "error": f"registry not found: {paths.registry}"}
        servers, secrets = load_registry_with_secrets(paths.registry)
        entry = next((item for item in servers if item["name"] == name), None)
        if entry is None:
            return {"ok": False, "name": name, "error": f"server not found: {name}" if name else "server name is required"}
        if not entry.get("enabled", True):
            return {"ok": False, "name": name, "error": f"server is disabled: {name}"}
        kind = entry["kind"]
        if kind == "http":
            parsed = urlparse(entry["url"])
            if parsed.scheme not in ("http", "https") or not parsed.netloc: raise ManageError("invalid HTTP URL")
            return {"ok": True, "name": name, "kind": "http", "tools": [], "detail": HTTP_TEST_DETAIL}
        if kind in ("gmail", "stdio"):
            command, args = wrapper_command(paths.registry, name)
            env, cwd = os.environ.copy(), None
            env["PATH"] = service_path(env.get("PATH", ""))
        tools, detail = _run_stdio_test(kind, command, args, env, cwd)
        return {"ok": True, "name": name, "kind": kind, "tools": tools, "detail": detail}
    except Exception as exc:
        return {"ok": False, "name": name, "error": scrub_text(str(exc) or type(exc).__name__, secrets)}

def cmd_run(name, registry_path=None):
    paths = get_paths()
    registry = Path(registry_path) if registry_path else paths.registry
    servers = load_registry(registry)
    entry = next((item for item in servers if item["name"] == name), None)
    if entry is None or not entry.get("enabled", True):
        sys.stderr.write(f"mcp-manage run: server not found or disabled: {name}\n")
        return 1
    env = os.environ.copy()
    env["PATH"] = service_path(env.get("PATH", ""))
    if entry["kind"] == "gmail":
        command, args = gmail_command(registry, name)
        cwd = None
    elif entry["kind"] == "stdio":
        command, args = entry["command"], list(entry.get("args", []))
        env.update(entry.get("env") or {})
        cwd = entry.get("cwd") or None
    else:
        sys.stderr.write("mcp-manage run: HTTP servers run inside Codex, not as stdio\n")
        return 1
    try:
        if cwd:
            os.chdir(cwd)
        if os.name == "nt":
            return subprocess.call([command] + args, env=env)
        os.execvpe(command, [command] + args, env)
    except Exception as exc:
        sys.stderr.write(f"mcp-manage run failed: {type(exc).__name__}\n")
        return 1

# Auth identity
def _first_nonempty(*values):
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""
def _jwt_payload(token):
    if not isinstance(token, str) or token.count(".") < 2 or not token.split(".")[1]:
        return None
    segment = token.split(".")[1]
    try:
        raw = base64.urlsafe_b64decode((segment + "=" * (-len(segment) % 4)).encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None
def extract_auth_identity(auth):
    if not isinstance(auth, dict):
        return ""
    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    payloads = [p for p in (_jwt_payload(t) for t in (
        tokens.get("id_token"), tokens.get("access_token"), auth.get("id_token"), auth.get("access_token"))) if p]
    email = _first_nonempty(auth.get("email"), tokens.get("email"))
    if not email:
        email = next((_first_nonempty(p.get("email")) for p in payloads if _first_nonempty(p.get("email"))), "")
    account_id = _first_nonempty(tokens.get("account_id"), auth.get("account_id"))
    if not account_id:
        account_id = next((_first_nonempty(p.get("chatgpt_account_id"), p.get("account_id"), p.get("sub"))
                           for p in payloads
                           if _first_nonempty(p.get("chatgpt_account_id"), p.get("account_id"), p.get("sub"))), "")
    if not email and not account_id: return ""
    return f"{email}|{account_id}" if (email and account_id) else (email or account_id)
def read_auth_identity(path):
    try:
        raw = Path(path).read_bytes()
    except FileNotFoundError:
        return ""
    except OSError:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return extract_auth_identity(data) if isinstance(data, dict) else None
def mask_email(email):
    text = str(email or "").strip()
    if not text:
        return "(без email)"
    if "@" in text:
        local, domain = text.split("@", 1)
        return f"{local[:2] if len(local) > 2 else local[:1]}***@{domain}"
    return text[:2] + "***"
def describe_identity(identity):
    if not identity:
        return "(без аккаунта)"
    email, _, account = identity.partition("|")
    parts = ([mask_email(email)] if email else []) + ([account[:6] + "***" if len(account) > 6 else account[:2] + "***"] if account else [])
    return "|".join(parts) if parts else "(без аккаунта)"

# State, logging, process control
def load_state(path):
    state = {"last_registry_hash": None, "last_auth_identity": None,
             "last_restart_at": "", "updated_at": None, "last_error": ""}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key in state:
                if key in data: state[key] = data[key]
    except Exception: pass
    return state
def save_state(path, state):
    payload = {key: state.get(key) for key in
               ("last_registry_hash", "last_auth_identity", "last_restart_at", "updated_at", "last_error")}
    payload["last_error"] = payload["last_error"] or ""
    payload["last_restart_at"] = payload["last_restart_at"] or ""
    ensure_dir(Path(path).parent, 0o700, force_mode=True)
    atomic_write_bytes(path, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), 0o600, False)
class Logger:
    def __init__(self, paths, echo=True):
        self.paths, self.echo = paths, echo
    def log(self, message):
        line = f"{now_utc()} {message}\n"
        try:
            ensure_dir(self.paths.state_dir, 0o700, force_mode=True)
            log_path = self.paths.log
            try:
                if log_path.stat().st_size > LOG_MAX_BYTES:
                    rotated = log_path.with_name(log_path.name + ".1")
                    os.replace(log_path, rotated)
                    try: os.chmod(rotated, 0o600)
                    except OSError: pass
            except FileNotFoundError: pass
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(log_path, flags, 0o600)
            try: os.fchmod(fd, 0o600); os.write(fd, line.encode("utf-8", "replace"))
            finally: os.close(fd)
        except Exception: pass
        if self.echo:
            try: sys.stdout.write(line); sys.stdout.flush()
            except Exception: pass
def find_main_pids():
    if not sys.platform.startswith("linux") or not os.path.isdir("/proc"): return []
    me, uid, pids = os.getpid(), os.getuid(), []
    try: entries = os.listdir("/proc")
    except OSError: return []
    for entry in entries:
        if not entry.isdigit(): continue
        pid = int(entry)
        if pid == me: continue
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid: continue
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError: continue
        argv = [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p] if raw else []
        if not argv: continue
        basename = os.path.basename(argv[0])
        if basename in SKIP_BASENAMES or basename.startswith("python"): continue
        cmdline = " ".join(argv)
        if "--type=" not in cmdline and any(marker in cmdline for marker in TARGET_MARKERS): pids.append(pid)
    return sorted(pids)
def _pid_alive(pid):
    try: os.kill(pid, 0)
    except OSError: return False
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        close = stat_text.rfind(")")
        if close >= 0 and stat_text[close + 2:].split()[:1] == ["Z"]: return False
    except OSError: pass
    return True
def process_start_epoch(pid):
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        close = stat_text.rfind(")")
        if close < 0: return None
        start_ticks = int(stat_text[close + 2:].split()[19])
        btime = next((int(line.split()[1]) for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines()
                      if line.startswith("btime ")), None)
        ticks = os.sysconf("SC_CLK_TCK")
        return btime + start_ticks / ticks if btime is not None and ticks > 0 else None
    except Exception: return None
def build_launch_env(home):
    env = os.environ.copy(); env["HOME"] = str(home)
    if not env.get("DISPLAY"):
        env["DISPLAY"] = ":1"
        for display in ("1", "0"):
            if Path(f"/tmp/.X11-unix/X{display}").exists(): env["DISPLAY"] = f":{display}"; break
    uid = os.getuid() if hasattr(os, "getuid") else 1000
    runtime = Path(f"/run/user/{uid}")
    if runtime.is_dir():
        env["XDG_RUNTIME_DIR"] = str(runtime)
        if (runtime / "bus").exists(): env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime / 'bus'}"
    parts = [str(home / ".local/bin"), "/usr/bin", "/bin"]
    for item in env.get("PATH", "").split(":"):
        if item and item not in parts: parts.append(item)
    env["PATH"] = ":".join(parts)
    return env
def restart_app(paths, pids, logger):
    launcher = paths.launcher
    if not launcher.exists():
        logger.log(f"restart: launcher not found: {launcher}"); return False
    old = set(pids)
    for pid in pids:
        try: os.kill(pid, signal.SIGTERM)
        except OSError: pass
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and any(_pid_alive(pid) for pid in pids): time.sleep(0.1)
    for pid in pids:
        if _pid_alive(pid):
            try: os.kill(pid, signal.SIGKILL)
            except OSError: pass
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline and any(_pid_alive(pid) for pid in pids): time.sleep(0.05)
    env = build_launch_env(get_home())
    try:
        proc = subprocess.Popen([str(launcher)], env=env, cwd=str(get_home()) if get_home().exists() else None,
                                start_new_session=True, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        logger.log(f"restart: failed to start launcher: {exc.strerror or type(exc).__name__}"); return False
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        if any(pid not in old for pid in find_main_pids()): return True
        if proc.poll() is not None and proc.returncode not in (0, None): return False
        time.sleep(0.25)
    return False

# Daemon
class SyncDaemon:
    def __init__(self, paths):
        self.paths, self.logger = paths, Logger(paths)
        self.state = load_state(paths.state)
        self.first_run = self.state.get("last_registry_hash") is None
        self.last_logged_error = ""
    def _set_error(self, message, secrets=None):
        message = scrub_text(message, secrets)
        self.state["last_error"] = message
        if message != self.last_logged_error:
            self.logger.log(f"error: {message}")
            self.last_logged_error = message
    def _save(self):
        self.state["updated_at"] = now_iso()
        try: save_state(self.paths.state, self.state)
        except Exception as exc: self.logger.log(f"state save error: {type(exc).__name__}")
    def _load_registry(self):
        secrets = []
        try:
            try: raw = self.paths.registry.read_bytes(); exists = True
            except FileNotFoundError: raw, exists = b"", False
            except OSError as exc: raise ManageError(f"cannot read registry: {exc.strerror or type(exc).__name__}")
            registry_hash = hashlib.sha256(raw).hexdigest()
            if not exists: return registry_hash, [], []
            try: data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError): raise ManageError("registry: invalid JSON")
            secrets = collect_secrets(data)
            return registry_hash, parse_registry_data(data, self.paths.registry), secrets
        except Exception as exc:
            self._set_error(str(exc) or type(exc).__name__, secrets)
            return None
    def tick(self, stop_event=None):
        loaded = self._load_registry()
        if loaded is None:
            self._save(); return
        registry_hash, servers, secrets = loaded
        first_run = self.first_run
        hash_changed = self.state.get("last_registry_hash") != registry_hash
        registry_changed = hash_changed and not first_run
        try: existing = self.paths.config.read_bytes()
        except FileNotFoundError: existing = None
        except OSError as exc:
            self._set_error(f"cannot read config: {exc.strerror or type(exc).__name__}", secrets)
            self._save(); return
        try:
            stale_mtime = False
            if existing is not None and self.paths.registry.exists():
                try: stale_mtime = self.paths.config.stat().st_mtime < self.paths.registry.stat().st_mtime
                except OSError: stale_mtime = False
            new_data, apply_needed = None, existing is None or hash_changed or stale_mtime
            if existing is not None:
                if marker_status(existing)[0] == "mismatch":
                    apply_needed = True
                else:
                    new_data = build_config_bytes(existing, servers, self.paths.registry)
                    apply_needed = apply_needed or new_data != existing
        except Exception as exc:
            self._set_error(str(exc) or type(exc).__name__, secrets)
            self._save(); return
        restart_needed = force_restart = config_modified = False
        if apply_needed:
            try:
                if new_data is None: new_data = build_config_bytes(existing, servers, self.paths.registry)
                config_modified = existing != new_data
                if config_modified or stale_mtime: atomic_write_bytes(self.paths.config, new_data, 0o600)
                else:
                    try: os.chmod(self.paths.config, 0o600)
                    except OSError: pass
            except Exception as exc:
                self._set_error(str(exc) or type(exc).__name__, secrets)
                self._save(); return
            self.state["last_registry_hash"] = registry_hash
            self.first_run = False
            self.state["last_error"] = self.last_logged_error = ""
            if config_modified:
                self.logger.log(f"config {'created' if existing is None else 'updated'}: servers={len(servers)}")
                restart_needed = force_restart = True
            if registry_changed:
                restart_needed = force_restart = True
                if not config_modified: self.logger.log("registry changed; restart needed")
        else:
            self.state["last_registry_hash"] = registry_hash
            self.first_run = False
        auth_changed = False
        identity = read_auth_identity(self.paths.auth)
        if identity is not None:
            previous = self.state.get("last_auth_identity")
            if first_run or previous is None: self.state["last_auth_identity"] = identity
            elif identity != previous:
                auth_changed = True
                self.state["last_auth_identity"] = identity
                self.logger.log(f"auth identity changed: {describe_identity(identity)} (MCP остаются подключены; перезапуск Codex выполняет auth-sync)")
        if restart_needed:
            pids = find_main_pids()
            if not pids: self.logger.log("restart skipped: Codex is not running")
            else:
                if stop_event is not None:
                    stop_event.wait(1.0)
                    if stop_event.is_set(): self._save(); return
                else: time.sleep(1.0)
                pids = find_main_pids()
                if not pids: self.logger.log("restart skipped: Codex is not running")
            if pids:
                self.logger.log("restarting Codex...")
                if restart_app(self.paths, pids, self.logger):
                    self.state["last_restart_at"] = now_iso()
                    self.state["last_error"] = self.last_logged_error = ""
                    self.logger.log("Codex restarted")
                else: self._set_error("failed to restart Codex")
        self._save()
def run_daemon(once=False):
    daemon = SyncDaemon(get_paths())
    if once:
        daemon.logger.log("mcp-sync daemon started")
        try: daemon.tick()
        except Exception as exc: daemon.logger.log(f"daemon error: {type(exc).__name__}")
        daemon.logger.log("mcp-sync daemon finished"); return 0
    stop_event = threading.Event()
    def handle_signal(_signum, _frame): stop_event.set()
    signal.signal(signal.SIGTERM, handle_signal); signal.signal(signal.SIGINT, handle_signal)
    daemon.logger.log("mcp-sync daemon started")
    while not stop_event.is_set():
        try: daemon.tick(stop_event)
        except Exception as exc: daemon.logger.log(f"daemon error: {type(exc).__name__}")
        if stop_event.wait(2.0): break
    daemon.logger.log("mcp-sync daemon stopped")
    return 0

# CLI
def print_json(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()
def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print_json({"ok": False, "error": "usage: mcp-manage.py apply|test <name>|run <name>|daemon [--once]"}); return 1
    command = args[0]
    if command == "run":
        if len(args) == 2:
            return cmd_run(args[1])
        if len(args) == 4 and args[1] == "--config":
            return cmd_run(args[3], args[2])
        sys.stderr.write("usage: mcp-manage.py run [--config <registry>] <name>\n"); return 1
    if command == "apply":
        if len(args) != 1: print_json({"ok": False, "error": "apply takes no arguments"}); return 1
        result = cmd_apply()
    elif command == "test":
        if len(args) > 2:
            print_json({"ok": False, "name": args[1] if len(args) > 1 else "", "error": "test takes one server name"}); return 1
        result = cmd_test(args[1] if len(args) == 2 else "")
    elif command == "daemon":
        once = False
        for arg in args[1:]:
            if arg != "--once": print_json({"ok": False, "error": f"unknown argument: {arg}"}); return 1
            once = True
        return run_daemon(once)
    else:
        print_json({"ok": False, "error": f"unknown command: {command}"}); return 1
    print_json(result)
    return 0 if result.get("ok") else 1
if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, BrokenPipeError):
        sys.exit(0)
