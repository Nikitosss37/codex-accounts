#!/usr/bin/env python3
# Локальный HTTP CONNECT-релей для прокси из proxy.json.
#
# Зачем: приложение Codex (Rust app-server) получает обрыв соединения при
# прямом CONNECT к немецкому прокси, а через локальный TCP-релей тот же запрос
# проходит. Chromium/webview тоже удобнее указать на локальный прокси без
# авторизации — релей сам подставляет Proxy-Authorization из proxy.json.
#
# Слушает 127.0.0.1:17890 (порт можно переопределить аргументом/RELAY_PORT).
# Запуск: python3 proxy-relay.py [порт]

import base64
import json
import os
import select
import socket
import stat
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROXY_FILE = HERE / "proxy.json"
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = int(os.environ.get("RELAY_PORT") or (sys.argv[1] if len(sys.argv) > 1 else 17890))
BUFSIZE = 65536
MAX_BUFFER = 512 * 1024
HANDSHAKE_TIMEOUT = 15.0
IDLE_TIMEOUT = 300.0
MAX_CONNECTIONS = 256
LOG_MAX_BYTES = 1024 * 1024

LOG_DIR = Path.home() / ".local" / "state" / "codex-accounts"
LOG_FILE = LOG_DIR / "proxy-relay.log"
_log_lock = threading.Lock()


def log(msg):
    line = time.strftime("%Y-%m-%dT%H:%M:%S ") + msg + "\n"
    with _log_lock:
        try:
            if LOG_DIR.is_symlink() or LOG_FILE.is_symlink():
                return
            os.makedirs(LOG_DIR, mode=0o700, exist_ok=True)
            try:
                if LOG_FILE.stat().st_size > LOG_MAX_BYTES:
                    os.replace(LOG_FILE, LOG_FILE.with_name(LOG_FILE.name + ".1"))
            except FileNotFoundError:
                pass
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(LOG_FILE, flags, 0o600)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return
                os.fchmod(fd, 0o600)
                os.write(fd, line.encode("utf-8", "replace"))
            finally:
                os.close(fd)
        except Exception:
            pass


class ProxyConfig:
    """Настройки прокси из proxy.json с перечитыванием при изменении файла."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.host = ""
        self.port = 0
        self.auth = ""
        self._stamp = None
        self._last_error = None
        try:
            self._stamp = self._stat_stamp()
            self.host, self.port, self.auth = self._parse()
        except Exception as e:
            # Не падаем в crash-loop: ждём, пока пользователь заполнит proxy.json.
            log(f"proxy.json load failed: {e} (relay ждёт настройки прокси)")
            self.host, self.port, self.auth = "", 0, ""

    def _stat_stamp(self):
        st = os.stat(self.path)
        return (st.st_mtime_ns, st.st_size)

    def _parse(self):
        d = json.loads(self.path.read_text(encoding="utf-8-sig"))
        server = str(d.get("server", "")).strip()
        if not server:
            raise ValueError("пустой server")
        server = server.split("://", 1)[-1].rstrip("/")
        host, _, port = server.partition(":")
        if not host:
            raise ValueError("не разобран server")
        port = int(port) if port else 8080
        if not (0 < port < 65536):
            raise ValueError("некорректный порт server")
        auth = ""
        if d.get("username"):
            tok = base64.b64encode(f"{d['username']}:{d.get('password', '')}".encode()).decode()
            auth = f"Proxy-Authorization: Basic {tok}\r\n"
        return host, port, auth

    def get(self):
        """Возвращает (host, port, auth_header); при ошибке чтения — старые настройки."""
        with self.lock:
            try:
                stamp = self._stat_stamp()
            except OSError as e:
                key = f"stat {type(e).__name__}: {e}"
                if key != self._last_error:
                    log(f"proxy.json reload failed, keeping old config: {key}")
                    self._last_error = key
                return self.host, self.port, self.auth
            if stamp != self._stamp:
                try:
                    host, port, auth = self._parse()
                except Exception as e:
                    key = f"{type(e).__name__}: {e}"
                    if key != self._last_error:
                        log(f"proxy.json reload failed, keeping old config: {key}")
                        self._last_error = key
                    if not isinstance(e, OSError):
                        # Файл прочитан, но содержимое плохое: не дёргаем его на каждом соединении.
                        self._stamp = stamp
                else:
                    self.host, self.port, self.auth = host, port, auth
                    self._stamp = stamp
                    self._last_error = None
                    log(f"proxy config reloaded: {host}:{port}")
            return self.host, self.port, self.auth


CONFIG = ProxyConfig(PROXY_FILE)


class Tunnel:
    def __init__(self, *socks):
        self.socks = socks
        self._lock = threading.Lock()
        self.last_activity = time.monotonic()
        self.aborted = False

    def touch(self):
        with self._lock:
            self.last_activity = time.monotonic()

    def idle_seconds(self):
        with self._lock:
            return time.monotonic() - self.last_activity

    def abort(self):
        with self._lock:
            self.aborted = True
        for s in self.socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass


def rewrite_request(head: bytes, auth_header: str) -> bytes:
    """Добавляет/заменяет Proxy-Authorization в заголовках запроса к прокси."""
    text = head.decode("iso-8859-1")
    lines = text.split("\r\n")
    if not lines:
        return head
    out = [lines[0]]
    has_auth = False
    for line in lines[1:]:
        if not line:
            break
        if line.lower().startswith("proxy-authorization:"):
            if auth_header:
                if not has_auth:
                    out.append(auth_header.strip("\r\n"))
                has_auth = True
            else:
                # В proxy.json нет логина/пароля — сохраняем заголовок клиента как есть.
                out.append(line)
        else:
            out.append(line)
    if not has_auth and auth_header:
        out.append(auth_header.strip("\r\n"))
    return ("\r\n".join(out) + "\r\n\r\n").encode("iso-8859-1")


def pump(src, dst, tunnel):
    """Одно направление туннеля: неблокирующие recv/send с буфером.

    Сокеты src/dst уже переведены в неблокирующий режим. select следит и за
    чтением src, и за записью dst, поэтому send не может зависнуть навсегда,
    если получатель перестал читать. Idle-таймер общий на оба направления.
    """
    buf = bytearray()
    eof = False
    try:
        while not tunnel.aborted:
            idle_left = IDLE_TIMEOUT - tunnel.idle_seconds()
            if idle_left <= 0:
                tunnel.abort()
                break
            timeout = min(1.0, idle_left)
            rlist = [] if (eof or len(buf) >= MAX_BUFFER) else [src]
            wlist = [dst] if buf else []
            if not rlist and not wlist:
                break
            try:
                readable, writable, _ = select.select(rlist, wlist, [], timeout)
            except InterruptedError:
                continue
            except Exception:
                tunnel.abort()
                break
            if tunnel.aborted:
                break

            if readable:
                try:
                    data = src.recv(BUFSIZE)
                except (BlockingIOError, InterruptedError):
                    data = None
                except Exception:
                    tunnel.abort()
                    break
                if data is not None:
                    if not data:
                        eof = True
                    else:
                        buf.extend(data)
                        tunnel.touch()

            if writable and buf:
                try:
                    sent = dst.send(buf)
                except (BlockingIOError, InterruptedError):
                    sent = None
                except Exception:
                    tunnel.abort()
                    break
                if sent is None:
                    pass
                elif sent > 0:
                    del buf[:sent]
                    tunnel.touch()
                else:
                    # send() вернул 0 — соединение закрыто.
                    tunnel.abort()
                    break

            if eof and not buf:
                break
    finally:
        if not tunnel.aborted:
            try:
                dst.shutdown(socket.SHUT_WR)
            except Exception:
                pass


def run_tunnel(client, upstream):
    tunnel = Tunnel(client, upstream)
    # select + неблокирующие сокеты: без этого sendall мог висеть вечно.
    try:
        client.setblocking(False)
        upstream.setblocking(False)
    except Exception:
        pass
    t1 = threading.Thread(target=pump, args=(client, upstream, tunnel), daemon=True)
    t2 = threading.Thread(target=pump, args=(upstream, client, tunnel), daemon=True)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    tunnel.abort()


_active = 0
_active_lock = threading.Lock()


def handle(client):
    global _active
    upstream = None
    try:
        host, port, auth = CONFIG.get()
        client.settimeout(HANDSHAKE_TIMEOUT)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = client.recv(8192)
            if not chunk:
                return
            buf += chunk
            if len(buf) > 65536:
                return
        head, rest = buf.split(b"\r\n\r\n", 1)
        head += b"\r\n\r\n"
        if not host or not port:
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return
        method = head.split(b" ", 1)[0].upper()
        upstream = socket.create_connection((host, port), timeout=HANDSHAKE_TIMEOUT)
        if method == b"CONNECT":
            upstream.sendall(rewrite_request(head, auth))
            # ответ прокси (до \r\n\r\n) возвращаем клиенту и дальше просто туннель
            resp = b""
            while b"\r\n\r\n" not in resp:
                chunk = upstream.recv(8192)
                if not chunk:
                    return
                resp += chunk
                if len(resp) > 65536:
                    return
            client.sendall(resp)
            if rest:
                upstream.sendall(rest)
        else:
            # обычный HTTP через прокси (на всякий случай)
            upstream.sendall(rewrite_request(head, auth))
            if rest:
                upstream.sendall(rest)
        client.setblocking(False)
        upstream.setblocking(False)
        run_tunnel(client, upstream)
    except Exception as e:
        log(f"error: {e!r}")
    finally:
        for s in (client, upstream):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
        with _active_lock:
            _active -= 1


def main():
    global _active
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((LISTEN_HOST, LISTEN_PORT))
    srv.listen(128)
    log(f"listening on {LISTEN_HOST}:{LISTEN_PORT} -> {CONFIG.host or 'proxy не настроен (proxy.json)'}:{CONFIG.port or '-'}")
    while True:
        try:
            client, _ = srv.accept()
        except Exception as e:
            log(f"accept error: {e!r}")
            time.sleep(0.5)
            continue
        with _active_lock:
            if _active >= MAX_CONNECTIONS:
                allowed = False
            else:
                _active += 1
                allowed = True
        if not allowed:
            try:
                client.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass
            continue
        try:
            threading.Thread(target=handle, args=(client,), daemon=True).start()
        except Exception as e:
            with _active_lock:
                _active -= 1
            try:
                client.close()
            except Exception:
                pass
            log(f"thread start error: {e!r}")


if __name__ == "__main__":
    main()
