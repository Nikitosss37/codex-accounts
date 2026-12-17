#!/usr/bin/env python3
"""Local stdio MCP server exposing Gmail over IMAP/SMTP (stdlib only)."""
import argparse, base64, email, email.policy, imaplib, json, os, re, signal
import smtplib, socket, ssl, sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from email.header import decode_header
from email.message import EmailMessage
from email.utils import make_msgid
from html.parser import HTMLParser
from urllib.parse import quote, quote_plus, unquote, urlsplit
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "gmail-mcp", "version": "1.0.0"}
IMAP_HOST, IMAP_PORT, IMAP_TIMEOUT = "imap.gmail.com", 993, 20
SMTP_HOST, SMTP_PORT, SMTP_TIMEOUT = "smtp.gmail.com", 465, 20
ALL_MAIL, INBOX = "[Gmail]/All Mail", "INBOX"
DEFAULT_LIMIT, MAX_LIMIT, MAX_BODY_CHARS, MAX_ERROR_CHARS = 10, 50, 30000, 500
class ConfigError(Exception): pass
class ToolError(Exception): pass
class ProxyTunnelError(ConnectionError): pass
class ServerShutdown(BaseException): pass
class Redactor:
    """Remove configured credentials and common secret patterns from text."""
    def __init__(self, secrets=()):
        self._secrets = []
        for secret in secrets: self.add(secret)
    def add(self, secret):
        if not isinstance(secret, str) or not secret: return
        for value in (secret, quote(secret, safe=""), quote_plus(secret)):
            if value and value not in self._secrets: self._secrets.append(value)
        self._secrets.sort(key=len, reverse=True)
    def scrub(self, text, limit=MAX_ERROR_CHARS):
        text = str(text)
        for secret in self._secrets: text = text.replace(secret, "[redacted]")
        text = re.sub(r"(?i)([a-z][a-z0-9+.-]*://)[^/\s@]+@", r"\1[redacted]@", text)
        text = re.sub(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key)\s*[:=]\s*[^\s,;]+", r"\1=[redacted]", text)
        text = re.sub(r"(?i)((?:proxy-)?authorization\s*[:=]\s*)(?:basic|bearer)?\s*[^\s,;]+", r"\1[redacted]", text)
        text = re.sub(r"\s+", " ", text).strip()
        return text[:limit] + "..." if len(text) > limit else text
def scrub_text(text, secrets=()): return Redactor(secrets).scrub(text)
def _to_bytes(value):
    if value is None: return b""
    if isinstance(value, (bytes, bytearray, memoryview)): return bytes(value)
    return str(value).encode("utf-8", "replace")
def _iter_values(data):
    if isinstance(data, (list, tuple)):
        for item in data: yield from _iter_values(item)
    else: yield data
@dataclass(frozen=True)
class ProxyConfig:
    host: str
    port: int
    username: object = None
    password: object = field(default=None, repr=False)
    @property
    def authorization(self):
        if self.username is None and self.password is None: return None
        raw = ("%s:%s" % (self.username or "", self.password or "")).encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")
def parse_proxy_url(url):
    if not isinstance(url, str) or not url.strip(): raise ValueError("proxy URL is empty")
    try: parts = urlsplit(url.strip()); host = parts.hostname
    except ValueError: raise ValueError("invalid proxy URL") from None
    if parts.scheme.lower() != "http": raise ValueError("proxy URL must use http://")
    if parts.query or parts.fragment or parts.path not in ("", "/"): raise ValueError("proxy URL must be http://[user:pass@]host:port")
    try: port = parts.port
    except ValueError: raise ValueError("invalid proxy port") from None
    if not host or any(ord(c) <= 32 or c in "/\\@" for c in host): raise ValueError("invalid proxy host")
    if port is None or not 1 <= port <= 65535: raise ValueError("proxy port is required")
    username = unquote(parts.username) if parts.username is not None else None
    password = unquote(parts.password) if parts.password is not None else None
    if username is not None and password is None: password = ""
    if username is None and password is not None: username = ""
    return ProxyConfig(host, port, username, password)
def resolve_proxy(cli_proxy, entry, environ=None):
    def parse(raw, label):
        try: return parse_proxy_url(raw)
        except ValueError as exc: raise ConfigError("invalid %s: %s" % (label, exc)) from None
    if cli_proxy is not None:
        return parse(cli_proxy, "--proxy") if cli_proxy.strip() else None
    for key in ("gmail_proxy_url", "proxy_url"):
        value = entry.get(key)
        if value is None or value == "": continue
        if not isinstance(value, str): raise ConfigError("invalid %s" % key)
        return parse(value, key)
    env = os.environ if environ is None else environ
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        value = env.get(key)
        if isinstance(value, str) and value.strip(): return parse(value, key)
    return None
@dataclass
class GmailConfig:
    email: str
    app_password: str = field(repr=False)
    proxy: object = None
    redactor: Redactor = field(default_factory=Redactor, repr=False)
def load_config(path, name, cli_proxy=None, environ=None):
    try:
        with open(path, "r", encoding="utf-8") as handle: data = json.load(handle)
    except FileNotFoundError: raise ConfigError("config file not found") from None
    except json.JSONDecodeError: raise ConfigError("invalid config JSON") from None
    except (OSError, UnicodeError): raise ConfigError("cannot read config file") from None
    if not isinstance(data, dict) or not isinstance(data.get("servers"), list):
        raise ConfigError("invalid config: expected a servers list")
    if "version" in data and data.get("version") != 1: raise ConfigError("unsupported config version")
    matches = [item for item in data["servers"] if isinstance(item, dict) and item.get("name") == name]
    if not matches: raise ConfigError("server not found: %s" % name)
    if len(matches) > 1: raise ConfigError("duplicate server name: %s" % name)
    entry = matches[0]
    if "enabled" in entry:
        if not isinstance(entry["enabled"], bool): raise ConfigError("invalid enabled flag")
        if not entry["enabled"]: raise ConfigError("server is disabled: %s" % name)
    if "kind" in entry and entry["kind"] != "gmail": raise ConfigError("server is not a gmail server")
    email_addr = entry.get("gmail_email")
    if (not isinstance(email_addr, str) or any(c in email_addr for c in "\r\n\0 \t") or email_addr.strip() != email_addr
            or email_addr.count("@") != 1 or not all(email_addr.split("@"))): raise ConfigError("invalid gmail_email")
    password = entry.get("gmail_app_password")
    if not isinstance(password, str) or not password.strip() or any(c in password for c in "\r\n\0"):
        raise ConfigError("invalid gmail_app_password")
    proxy = resolve_proxy(cli_proxy, entry, environ)
    redactor = Redactor((password, email_addr))
    if proxy is not None:
        for secret in (proxy.password, proxy.authorization): redactor.add(secret)
        if len(proxy.username or "") >= 4: redactor.add(proxy.username)
    return GmailConfig(email_addr, password, proxy, redactor)
def _format_authority(host, port):
    if ":" in host and not host.startswith("["): host = "[%s]" % host
    return "%s:%d" % (host, port)
def connect_proxy_tunnel(proxy, target_host, target_port, timeout=IMAP_TIMEOUT):
    sock = socket.create_connection((proxy.host, proxy.port), timeout=timeout)
    try:
        if hasattr(sock, "settimeout"): sock.settimeout(timeout)
        authority = _format_authority(target_host, target_port)
        lines = ["CONNECT %s HTTP/1.1" % authority, "Host: %s" % authority, "Proxy-Connection: keep-alive"]
        if proxy.authorization: lines.append("Proxy-Authorization: %s" % proxy.authorization)
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk: raise ProxyTunnelError("proxy closed connection during CONNECT")
            buf.extend(chunk)
            if len(buf) > 65536: raise ProxyTunnelError("proxy CONNECT response too large")
        head, _, rest = bytes(buf).partition(b"\r\n\r\n")
        if rest: raise ProxyTunnelError("unexpected data after proxy CONNECT response")
        status = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        match = re.match(r"^HTTP/\d(?:\.\d)?\s+(\d{3})(?:\s|$)", status)
        if not match: raise ProxyTunnelError("invalid proxy CONNECT response")
        if match.group(1) != "200": raise ProxyTunnelError("proxy CONNECT failed (HTTP %s)" % match.group(1))
        return sock
    except Exception:
        try: sock.close()
        except Exception: pass
        raise
def open_tls_socket(host, port, proxy=None, timeout=IMAP_TIMEOUT, ssl_context=None):
    context = ssl_context or ssl.create_default_context()
    raw = (socket.create_connection((host, port), timeout=timeout) if proxy is None
           else connect_proxy_tunnel(proxy, host, port, timeout))
    try:
        if hasattr(raw, "settimeout"): raw.settimeout(timeout)
        tls = context.wrap_socket(raw, server_hostname=host)
        if hasattr(tls, "settimeout"): tls.settimeout(timeout)
        return tls
    except Exception:
        try: raw.close()
        except Exception: pass
        raise
class GmailIMAP4(imaplib.IMAP4_SSL):
    def __init__(self, host=IMAP_HOST, port=IMAP_PORT, *, proxy=None, timeout=IMAP_TIMEOUT, ssl_context=None):
        self._proxy, self._timeout = proxy, timeout
        self._ctx = ssl_context or ssl.create_default_context()
        super().__init__(host, port, ssl_context=self._ctx, timeout=timeout)
    def _create_socket(self, timeout):
        if timeout is not None and not timeout: raise ValueError("Non-blocking socket is not supported")
        return open_tls_socket(self.host, self.port, proxy=self._proxy,
                               timeout=timeout if timeout is not None else self._timeout, ssl_context=self._ctx)
class GmailSMTP(smtplib.SMTP_SSL):
    def __init__(self, host=SMTP_HOST, port=SMTP_PORT, *, proxy=None, timeout=SMTP_TIMEOUT, ssl_context=None):
        self._proxy, self._timeout = proxy, timeout
        super().__init__(host, port, timeout=timeout, context=ssl_context or ssl.create_default_context())
    def _get_socket(self, host, port, timeout):
        if timeout is None or timeout is socket._GLOBAL_DEFAULT_TIMEOUT: timeout = self._timeout
        return open_tls_socket(host, port, proxy=self._proxy, timeout=timeout, ssl_context=self.context)
ProxiedIMAP4_SSL, ProxiedSMTP_SSL = GmailIMAP4, GmailSMTP
def create_imap_client(config): return GmailIMAP4(IMAP_HOST, IMAP_PORT, proxy=config.proxy, timeout=IMAP_TIMEOUT)
def create_smtp_client(config): return GmailSMTP(SMTP_HOST, SMTP_PORT, proxy=config.proxy, timeout=SMTP_TIMEOUT)
def _is_ok(response):
    if isinstance(response, (tuple, list)) and response: response = response[0]
    if isinstance(response, bytes): response = response.decode("ascii", "replace")
    return str(response).strip().upper() == "OK"
def quote_imap_string(value):
    if any(ch in value for ch in "\r\n\0"): raise ToolError("value contains invalid control characters")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
class _HTMLTextExtractor(HTMLParser):
    BLOCKS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
              "blockquote", "table", "ul", "ol", "hr"}
    SKIP = {"script", "style"}
    def __init__(self):
        super().__init__(convert_charrefs=True); self._parts, self._skip = [], 0
    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP: self._skip += 1
        elif tag in self.BLOCKS: self._parts.append("\n")
        elif tag == "td": self._parts.append(" ")
    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip: self._skip -= 1
        elif tag in self.BLOCKS: self._parts.append("\n")
    def handle_data(self, data):
        if not self._skip: self._parts.append(data)
    def text(self):
        text = re.sub(r" *\n *", "\n", re.sub(r"[ \t]+", " ", "".join(self._parts).replace("\xa0", " ")))
        return re.sub(r"\n{3,}", "\n\n", text).strip()
def strip_html(markup):
    parser = _HTMLTextExtractor()
    try:
        parser.feed(markup); parser.close()
    except Exception:
        return re.sub(r"<[^>]+>", " ", markup)
    return parser.text()
def decode_mime_header(value):
    if value is None: return ""
    if isinstance(value, bytes): value = value.decode("utf-8", "replace")
    text = str(value)
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in text): text = text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    if not text: return ""
    try: chunks = decode_header(text)
    except Exception: chunks = [(text, None)]
    out = []
    for chunk, charset in chunks:
        if isinstance(chunk, bytes):
            try: out.append(chunk.decode(charset or "utf-8", "replace"))
            except LookupError: out.append(chunk.decode("utf-8", "replace"))
        else: out.append(str(chunk))
    return "".join(out).replace("\r", " ").replace("\n", " ").strip()
def parse_header_block(raw):
    msg = email.message_from_bytes(_to_bytes(raw), policy=email.policy.compat32)
    return {name: decode_mime_header(msg.get(name, "")) for name in ("From", "To", "Cc", "Date", "Subject")}
def _first_int(data):
    for value in _iter_values(data):
        if isinstance(value, int): return value
        match = re.search(rb"\d+", _to_bytes(value))
        if match: return int(match.group(0))
    return None
def _parse_uid_list(data):
    uids = set()
    for value in _iter_values(data):
        for token in re.findall(rb"\d+", _to_bytes(value)): uids.add(int(token))
    return sorted(uids)
def select_mailbox(client, mailbox, fallback=None):
    for name in (mailbox, fallback):
        if name is None: continue
        try:
            typ, data = client.select(quote_imap_string(name), readonly=True)
            if _is_ok(typ): return data
        except Exception: continue
    raise ToolError("cannot open mailbox")
def _uid_search(client, query):
    if not query.strip(): typ, data = client.uid("SEARCH", "ALL")
    else:
        quoted = quote_imap_string(query)
        if not quoted.isascii(): quoted = quoted.encode("utf-8")
        typ, data = client.uid("SEARCH", "X-GM-RAW", quoted)
    if not _is_ok(typ): raise ToolError("Gmail search failed")
    return _parse_uid_list(data)
def _parse_fetch_records(data):
    if data is None: return []
    if isinstance(data, tuple) and len(data) == 2 and all(
            isinstance(part, (bytes, bytearray, memoryview)) for part in data): items = [data]
    elif isinstance(data, (bytes, bytearray, memoryview, str)): items = [data]
    else: items = list(data)
    records, index = [], 0
    while index < len(items):
        item = items[index]
        if isinstance(item, tuple) and len(item) >= 2:
            meta, literal = _to_bytes(item[0]), _to_bytes(item[1])
            match = re.search(rb"\bUID\s+(\d+)", meta)
            if not match and index + 1 < len(items): match = re.search(rb"\bUID\s+(\d+)", _to_bytes(items[index + 1]))
            records.append((int(match.group(1)) if match else None, literal))
        elif isinstance(item, (bytes, bytearray, memoryview)):
            meta = bytes(item); match = re.search(rb"\bUID\s+(\d+)", meta)
            if match and (b"BODY" in meta.upper() or b"FETCH" in meta.upper() or b"\r\n\r\n" in meta):
                literal = meta.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in meta else None
                if literal is None and index + 1 < len(items) and isinstance(
                        items[index + 1], (bytes, bytearray, memoryview)):
                    following = bytes(items[index + 1])
                    if not re.search(rb"\bUID\s+\d+", following) and following.strip() != b")":
                        literal, index = following, index + 1
                records.append((int(match.group(1)), literal or b""))
        index += 1
    return records
def fetch_headers(client, uids):
    if not uids: return []
    typ, data = client.uid("FETCH", ",".join(str(uid) for uid in uids),
                           "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
    if not _is_ok(typ): raise ToolError("could not fetch message headers")
    records = _parse_fetch_records(data)
    by_uid = {uid: raw for uid, raw in records if uid is not None}
    result = []
    for index, uid in enumerate(uids):
        raw = by_uid.get(uid)
        if raw is None and len(records) == len(uids) and records[index][0] is None: raw = records[index][1]
        result.append((uid, raw or b""))
    return result
def extract_message_bytes(data):
    if data is None: return None
    if isinstance(data, (bytes, bytearray, memoryview)): return bytes(data)
    if isinstance(data, tuple) and len(data) == 2 and isinstance(data[1], (bytes, bytearray, memoryview)):
        return bytes(data[1])
    items = list(data) if isinstance(data, (list, tuple)) else [data]
    for index, item in enumerate(items):
        if isinstance(item, tuple) and len(item) >= 2 and item[1] is not None: return _to_bytes(item[1])
        if isinstance(item, (bytes, bytearray, memoryview)):
            raw = bytes(item); upper = raw.upper()
            if b"BODY" in upper and index + 1 < len(items) and isinstance(
                    items[index + 1], (bytes, bytearray, memoryview)): return bytes(items[index + 1])
            if b"\n" in raw and (b"FROM:" in upper or b"SUBJECT:" in upper or b"\r\n\r\n" in raw or b"\n\n" in raw):
                return raw
    return None
def _decode_part(part):
    payload = part.get_payload(decode=True)
    if payload is None:
        payload = part.get_payload()
        return payload.decode("utf-8", "replace") if isinstance(payload, bytes) else str(payload or "")
    charset = part.get_content_charset() or "utf-8"
    for encoding in (charset, "utf-8", "latin-1"):
        try: return payload.decode(encoding, "replace")
        except LookupError: continue
    return payload.decode("utf-8", "replace")
def extract_body_and_attachments(message):
    plain, html_parts, attachments = [], [], []
    for part in (message.walk() if message.is_multipart() else [message]):
        if part.is_multipart(): continue
        filename = part.get_filename()
        if filename:
            name = decode_mime_header(filename)
            if name and name not in attachments: attachments.append(name)
            continue
        content_type = part.get_content_type().lower()
        if content_type == "text/plain":
            text = _decode_part(part)
            if text.strip(): plain.append(text)
        elif content_type == "text/html":
            text = strip_html(_decode_part(part))
            if text.strip(): html_parts.append(text)
    body = "\n\n".join(plain) if plain else ("\n\n".join(html_parts) if html_parts else "")
    return body, attachments
def _status_counts(client):
    total = _first_int(select_mailbox(client, INBOX)); unread = None
    try:
        typ, data = client.status(quote_imap_string(INBOX), "(MESSAGES UNREAD)")
        if _is_ok(typ):
            blob = b" ".join(_to_bytes(value) for value in _iter_values(data))
            match = re.search(rb"\bUNREAD\s+(\d+)", blob)
            if match: unread = int(match.group(1))
            if total is None:
                match = re.search(rb"\bMESSAGES\s+(\d+)", blob)
                total = int(match.group(1)) if match else total
    except Exception: pass
    if unread is None:
        typ, data = client.uid("SEARCH", "UNSEEN")
        if _is_ok(typ): unread = len(_parse_uid_list(data))
    return unread or 0, total or 0
class GmailService:
    def __init__(self, config, imap_factory=None, smtp_factory=None):
        self.config = config
        self._imap_factory, self._smtp_factory = imap_factory or create_imap_client, smtp_factory or create_smtp_client
    @contextmanager
    def _imap_session(self):
        client = self._imap_factory(self.config)
        try:
            if not _is_ok(client.login(self.config.email, self.config.app_password)):
                raise ToolError("IMAP login failed")
            yield client
        finally:
            try: client.logout()
            except Exception: pass
    def status(self):
        with self._imap_session() as client:
            unread, total = _status_counts(client)
            return {"email": self.config.email, "unread": unread, "total": total}
    def search(self, query, limit=DEFAULT_LIMIT):
        limit = _parse_limit(limit)
        with self._imap_session() as client:
            select_mailbox(client, ALL_MAIL, INBOX)
            uids = _parse_uid_list(_uid_search(client, query))
            latest = list(reversed(uids[-limit:])) if limit > 0 else []
            results = []
            for uid, raw_headers in fetch_headers(client, latest):
                headers = parse_header_block(raw_headers)
                results.append({"uid": str(uid), "from": headers["From"], "subject": headers["Subject"], "date": headers["Date"]})
            return results
    def read_message(self, uid):
        with self._imap_session() as client:
            select_mailbox(client, ALL_MAIL, INBOX)
            typ, data = client.uid("FETCH", str(uid), "(BODY.PEEK[])")
            if not _is_ok(typ): raise ToolError("could not fetch message")
            raw = extract_message_bytes(data)
            if raw is None: raise ToolError("message not found")
            message = email.message_from_bytes(raw, policy=email.policy.default)
            headers = {name: decode_mime_header(message.get(name, "")) for name in ("From", "To", "Cc", "Date", "Subject")}
            body, attachments = extract_body_and_attachments(message)
            if len(body) > MAX_BODY_CHARS: body = body[:MAX_BODY_CHARS]
            return {"uid": str(uid), "from": headers["From"], "to": headers["To"], "cc": headers["Cc"],
                    "date": headers["Date"], "subject": headers["Subject"], "body": body, "attachments": attachments}
    def send(self, to, subject, body, cc="", bcc=""):
        message = EmailMessage()
        message["From"] = self.config.email; message["To"] = to
        if cc: message["Cc"] = cc
        if bcc: message["Bcc"] = bcc
        message["Subject"] = subject
        message_id = make_msgid(domain=self.config.email.rsplit("@", 1)[1])
        message["Message-ID"] = message_id; message.set_content(body)
        client = self._smtp_factory(self.config)
        try:
            if not _smtp_login_ok(client.login(self.config.email, self.config.app_password)):
                raise ToolError("SMTP login failed")
            refused = client.send_message(message)
            if isinstance(refused, dict) and refused:
                raise ToolError("SMTP refused delivery for %d recipient(s)" % len(refused))
        finally:
            try: client.quit()
            except Exception: pass
        return {"success": True, "message_id": message_id}
def _smtp_login_ok(result):
    if result is None or result is True: return True
    if isinstance(result, (tuple, list)) and result:
        try: return 200 <= int(result[0]) < 300
        except (TypeError, ValueError): return False
    return False
def _parse_limit(value):
    if value is None: return DEFAULT_LIMIT
    if isinstance(value, bool) or not isinstance(value, int): raise ToolError("limit must be an integer")
    if value < 1: raise ToolError("limit must be at least 1")
    return min(value, MAX_LIMIT)
def _parse_uid(value):
    if not isinstance(value, str): raise ToolError("uid must be a string")
    uid = value.strip()
    if not uid.isdigit() or int(uid) < 1: raise ToolError("uid must be a positive integer string")
    return str(int(uid))
def _address_value(value, field_name, required):
    if value is None:
        if required: raise ToolError("%s is required" % field_name)
        return ""
    if not isinstance(value, str): raise ToolError("%s must be a string" % field_name)
    if any(ch in value for ch in "\r\n\0"): raise ToolError("%s must not contain line breaks" % field_name)
    value = value.strip()
    if required and not value: raise ToolError("%s is required" % field_name)
    return value
def _subject_value(value):
    if not isinstance(value, str): raise ToolError("subject must be a string")
    if any(ch in value for ch in "\r\n\0"): raise ToolError("subject must not contain line breaks")
    return value
TOOLS = [
    {"name": "gmail_status", "description": "Verify Gmail IMAP login and return unread/total INBOX counts.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "gmail_search", "description": "Search all mail via Gmail IMAP X-GM-RAW (read-only); empty query lists recent messages.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "Gmail search query; empty lists recent messages."},
         "limit": {"type": "integer", "description": "Maximum results (default 10, max 50).",
                   "default": DEFAULT_LIMIT, "minimum": 1, "maximum": MAX_LIMIT}},
         "required": ["query"], "additionalProperties": False}},
    {"name": "gmail_read", "description": "Read a message by UID without marking it as read.",
     "inputSchema": {"type": "object", "properties": {
         "uid": {"type": "string", "description": "IMAP UID from gmail_search."}},
         "required": ["uid"], "additionalProperties": False}},
    {"name": "gmail_send", "description": "Send a plain-text email through Gmail SMTP.",
     "inputSchema": {"type": "object", "properties": {
         "to": {"type": "string", "description": "Recipient address(es)."}, "subject": {"type": "string", "description": "Subject line."},
         "body": {"type": "string", "description": "Plain-text body."}, "cc": {"type": "string", "description": "Optional Cc address(es)."},
         "bcc": {"type": "string", "description": "Optional Bcc address(es)."}},
         "required": ["to", "subject", "body"], "additionalProperties": False}},
]
def _rpc_result(request_id, result):
    return {"jsonrpc": "2.0", "id": request_id, "result": result}
def _rpc_error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
class MCPServer:
    def __init__(self, config, service=None):
        self.config = config
        self.service = service or GmailService(config)
    def _scrub(self, text): return self.config.redactor.scrub(text)
    def _tool_error(self, message):
        return {"content": [{"type": "text", "text": self._scrub(message) or "Tool failed"}], "isError": True}
    def _call_tool(self, name, arguments):
        if name == "gmail_status": return self.service.status()
        if name == "gmail_search":
            query = arguments.get("query")
            if not isinstance(query, str): raise ToolError("query must be a string")
            return self.service.search(query, _parse_limit(arguments.get("limit")))
        if name == "gmail_read": return self.service.read_message(_parse_uid(arguments.get("uid")))
        if name == "gmail_send":
            to = _address_value(arguments.get("to"), "to", True)
            subject = _subject_value(arguments.get("subject"))
            body = arguments.get("body")
            if not isinstance(body, str): raise ToolError("body must be a string")
            cc = _address_value(arguments.get("cc"), "cc", False)
            bcc = _address_value(arguments.get("bcc"), "bcc", False)
            return self.service.send(to, subject, body, cc, bcc)
        raise ToolError("Unknown tool: %s" % name)
    def handle(self, message):
        if not isinstance(message, dict): return _rpc_error(None, -32600, "Invalid Request")
        has_id, request_id, method = "id" in message, message.get("id"), message.get("method")
        if not isinstance(method, str):
            return _rpc_error(request_id, -32600, "Invalid Request") if has_id else None
        if method in ("notifications/initialized", "notifications/cancelled"): return None
        if not has_id: return None
        params = message.get("params")
        if method == "initialize":
            requested = params.get("protocolVersion") if isinstance(params, dict) else None
            version = requested if isinstance(requested, str) and requested.strip() else DEFAULT_PROTOCOL_VERSION
            return _rpc_result(request_id, {"protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}}, "serverInfo": dict(SERVER_INFO)})
        if method == "ping": return _rpc_result(request_id, {})
        if method == "tools/list": return _rpc_result(request_id, {"tools": TOOLS})
        if method == "tools/call":
            if not isinstance(params, dict): return _rpc_error(request_id, -32602, "Invalid params")
            name, arguments = params.get("name"), params.get("arguments")
            if arguments is None: arguments = {}
            try:
                if not isinstance(name, str): raise ToolError("Tool name must be a string")
                if not isinstance(arguments, dict): raise ToolError("Tool arguments must be an object")
                result = self._call_tool(name, arguments)
                text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, separators=(",", ":"))
                return _rpc_result(request_id, {"content": [{"type": "text", "text": text}], "isError": False})
            except Exception as exc:
                try: detail = str(exc).strip()
                except Exception: detail = ""
                return _rpc_result(request_id, self._tool_error(detail or type(exc).__name__))
        return _rpc_error(request_id, -32601, "Method not found")
def handle_message(message, config, service=None):
    return MCPServer(config, service=service).handle(message)
_SHUTDOWN = False
_WRITING = False
def _signal_handler(signum, frame):
    global _SHUTDOWN
    _SHUTDOWN = True
    if not _WRITING: raise ServerShutdown()
def _configure_stdio():
    settings = ((sys.stdin, {"encoding": "utf-8", "errors": "replace"}),
                (sys.stdout, {"encoding": "utf-8", "errors": "replace", "newline": "\n"}),
                (sys.stderr, {"encoding": "utf-8", "errors": "backslashreplace"}))
    for stream, kwargs in settings:
        try:
            if hasattr(stream, "reconfigure"): stream.reconfigure(**kwargs)
        except Exception: pass
def run_stdio(server, stdin=None, stdout=None, stderr=None):
    global _SHUTDOWN, _WRITING
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    _SHUTDOWN = False
    try:
        while not _SHUTDOWN:
            try: line = stdin.readline()
            except ServerShutdown: break
            if not line: break
            if not line.strip(): continue
            try: message = json.loads(line)
            except (json.JSONDecodeError, UnicodeError): response = _rpc_error(None, -32700, "Parse error")
            else:
                try: response = server.handle(message)
                except Exception:
                    response = (_rpc_error(message.get("id"), -32603, "Internal error")
                                if isinstance(message, dict) and "id" in message else None)
                    print("gmail-mcp: request failed", file=stderr, flush=True)
            if response is not None:
                _WRITING = True
                try:
                    stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
                    stdout.flush()
                finally: _WRITING = False
            if _SHUTDOWN: break
    except ServerShutdown: pass
def main(argv=None):
    class Parser(argparse.ArgumentParser):
        def error(self, message): raise ConfigError(message)
    parser = Parser(prog="mcp-gmail-server.py", description="Local stdio MCP server exposing Gmail over IMAP/SMTP")
    parser.add_argument("--config", required=True, help="Path to server registry JSON")
    parser.add_argument("--name", required=True, help="Server entry name in registry JSON")
    parser.add_argument("--proxy", default=None, help="Optional HTTP CONNECT proxy URL (overrides config/env)")
    try:
        args = parser.parse_args(argv)
        config = load_config(args.config, args.name, cli_proxy=args.proxy)
    except ConfigError as exc:
        print("gmail-mcp: %s" % exc, file=sys.stderr, flush=True)
        return 1
    _configure_stdio()
    for signum in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
        if signum is not None:
            try: signal.signal(signum, _signal_handler)
            except (ValueError, OSError): pass
    try: run_stdio(MCPServer(config))
    except (ServerShutdown, KeyboardInterrupt, BrokenPipeError): return 0
    except Exception:
        print("gmail-mcp: internal error", file=sys.stderr, flush=True)
        return 1
    return 0
if __name__ == "__main__":
    raise SystemExit(main())
