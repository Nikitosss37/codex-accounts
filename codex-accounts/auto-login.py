# auto-login.py — автоматический вход codex-multi-auth в аккаунты ChatGPT (режим --manual + camoufox через прокси).
# Формат accounts.txt: email | пароль | TOTP-секрет [| телефон (для верификации OpenAI)]
# Каждый аккаунт:
#   1) `codex-multi-auth login --manual` с прокси-окружением (NODE_USE_ENV_PROXY=1, HTTPS_PROXY=немецкий)
#      — тогда и обмен токена на серверной стороне уходит не с российского IP;
#   2) перехват OAuth-ссылки;
#   3) camoufox (через тот же прокси) заполняет email -> пароль -> TOTP -> (телефон -> SMS-код) -> consent;
#   4) Телефон (если OpenAI требует): авто-покупка номера через 5sim API (fivesim_api),
#      SMS-код ловится тем же API; не удалось — запасной receive-smss; вручную — sms-code.txt;
#   5) callback URL вставляется в stdin инструмента; итог в auto-login.log.
# Запуск: py auto-login.py [фильтр по email или номеру]
import hashlib, json, os, re, shutil, stat, subprocess, sys, time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

HERE = Path(__file__).parent
LOGF = HERE / "auto-login.log"
DEBUG = HERE / "debug"
SMSF = HERE / "sms-code.txt"
DEBUG.mkdir(mode=0o700, exist_ok=True)
try:
    os.chmod(DEBUG, 0o700)
except Exception:
    pass
CODE_MIN_LEN = 4
CODE_MAX_LEN = 10
_CURRENT_EMAIL = ""
_MASK_PARAMS = ("code", "token", "access_token", "refresh_token", "id_token", "state", "auth_code")
STATE_DIR = Path.home() / ".local" / "state" / "codex-accounts"
# Только явные фразы про аккаунт: не ловим случайные слова вроде "suspended"
# в тексте страницы (иначе возможны ложные метки «заблокирован»).
DEACTIVATED_PHRASES = (
    "deleted or deactivated",
    "account has been deleted",
    "account is deactivated",
    "account has been deactivated",
    "account was deactivated",
    "account deactivated",
    "account_deactivated",
    "account is suspended",
    "account has been suspended",
    "account was suspended",
    "account suspended",
    "account_suspended",
    "account is disabled",
    "account has been disabled",
    "account_disabled",
)


def _safe_name(email):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", (email or "").split("@")[0])[:60] or "account"


def marker_path(email):
    """Постоянная метка «аккаунт удалён/деактивирован OpenAI»."""
    return STATE_DIR / f"deactivated-{_safe_name(email)}.json"


def write_deactivated_marker(email):
    """Атомарно записывает метку деактивации (каталог 700, файл 600)."""
    state_dir = STATE_DIR
    state_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(state_dir, 0o700)
    except Exception:
        pass
    path = marker_path(email)
    data = json.dumps({
        "email": email,
        "detected_at_ms": int(time.time() * 1000),
        "reason": "deleted_or_deactivated",
    }, ensure_ascii=False)
    tmp = state_dir / f".{path.name}.{os.getpid()}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
                 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(str(tmp), 0o600)
        os.replace(str(tmp), str(path))
        try:
            os.chmod(str(path), 0o600)
        except Exception:
            pass
    except Exception:
        try:
            os.unlink(str(tmp))
        except Exception:
            pass
        raise
    return path


def is_deactivated_text(text):
    low = (text or "").lower()
    return any(phrase in low for phrase in DEACTIVATED_PHRASES)


def sms_file(email=None):
    """Per-account файл с SMS-кодом (если email известен), иначе общий sms-code.txt."""
    if email:
        return HERE / f"sms-code-{_safe_name(email)}.txt"
    return SMSF


def mask_url(url):
    """Маскирует секретные query-параметры (code/token/state) в URL для логов."""
    if not url:
        return ""
    pat = r"([?&](?:" + "|".join(_MASK_PARAMS) + r")=)[^&#\s]*"
    return re.sub(pat, r"\1***", str(url), flags=re.IGNORECASE)


def _open_secure(path, mode="a", encoding="utf-8", errors=None):
    """Открывает файл с правами 0600 и без перехода по symlink (O_NOFOLLOW)."""
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    flags |= os.O_APPEND if "a" in mode else os.O_TRUNC
    fd = os.open(str(path), flags, 0o600)
    try:
        os.chmod(fd, 0o600)
    except Exception:
        pass
    kw = {"encoding": encoding}
    if errors:
        kw["errors"] = errors
    return os.fdopen(fd, mode, **kw)


def stop_login_proc(proc, wait=5):
    """Останавливает login-процесс; на Windows — всё дерево (cmd -> node)."""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=10,
                )
            except Exception:
                try: proc.kill()
                except Exception: pass
        else:
            try:
                proc.terminate()
                proc.wait(timeout=wait)
            except Exception:
                try: proc.kill()
                except Exception: pass
        try:
            proc.wait(timeout=wait)
        except Exception:
            try: proc.kill()
            except Exception: pass
    except Exception:
        pass


def debug_suffix():
    parts = [_safe_name(_CURRENT_EMAIL), f"p{os.getpid()}"]
    return "-".join(p for p in parts if p)

_proxy_file = HERE / "proxy.json"
PROXY = json.loads(_proxy_file.read_text(encoding="utf-8-sig")) if _proxy_file.exists() else {}


def load_blocked_proxy_rules():
    """Локальный список запрещённых прокси (~/.config/codex-accounts/blocked-proxies.json)."""
    env = os.environ.get("CODEX_BLOCKED_PROXIES_FILE")
    home = Path(os.environ.get("HOME") or str(Path.home()))
    path = Path(env).expanduser() if isinstance(env, str) and env.strip() else home / ".config/codex-accounts/blocked-proxies.json"
    hosts, hostports = set(), set()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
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
    items = data if isinstance(data, list) else []
    if isinstance(data, dict):
        for key in ("hosts", "hostports", "blocked"):
            if isinstance(data.get(key), list):
                items = list(items) + list(data[key])
    for item in items:
        add_item(item)
    return hosts, hostports


def _proxy_is_blocked(proxy, rules):
    hosts, hostports = rules
    hp = _proxy_hostport(proxy)
    if not hp:
        return False
    host = hp.rsplit(":", 1)[0]
    return hp in hostports or host in hosts


def load_proxy_list():
    """Ротационные прокси из proxies.json (список dict'ов или строк 'host:port:user:pass').
    Нет файла — только немецкий из proxy.json."""
    f = HERE / "proxies.json"
    out = []
    if f.exists():
        try:
            for item in json.loads(f.read_text(encoding="utf-8-sig")):
                if isinstance(item, str):
                    parts = item.split(":", 3)
                    if len(parts) == 4:
                        out.append({"server": f"http://{parts[0]}:{parts[1]}",
                                    "username": parts[2], "password": parts[3]})
                elif isinstance(item, dict) and item.get("server"):
                    out.append(item)
        except Exception:
            out = []
    if not out:
        out = [PROXY]
    blocked = load_blocked_proxy_rules()
    return [cand for cand in out if not _proxy_is_blocked(cand, blocked)]


def proxy_url(proxy):
    """http://user:pass@host:port из dict'а прокси; None если прокси нет."""
    if not proxy.get("server"):
        return None
    rest = proxy["server"].split("://", 1)[-1]
    if proxy.get("username"):
        return "http://{u}:{p}@{rest}".format(
            u=quote(proxy.get("username") or "", safe=""),
            p=quote(proxy.get("password") or "", safe=""), rest=rest)
    return "http://" + rest


PROXY_URL = proxy_url(PROXY)  # None — работа без прокси


def account_proxies_path():
    """Путь к JSON привязок аккаунт -> прокси."""
    override = os.environ.get("AUTO_LOGIN_ACCOUNT_PROXIES")
    if override:
        return Path(override).expanduser()
    multi_dir = os.environ.get("CODEX_MULTI_AUTH_DIR")
    if multi_dir:
        return Path(multi_dir).expanduser() / "account-proxies.json"
    return Path.home() / ".codex" / "multi-auth" / "account-proxies.json"


def parse_proxy_url(s):
    """'http://user:pass@host:port' -> dict для camoufox; None если пусто/битый."""
    if not isinstance(s, str):
        return None
    s = s.strip()
    if not s:
        return None
    if "://" not in s:
        s = "http://" + s
    try:
        parts = urlsplit(s)
        netloc = parts.netloc.rsplit("@", 1)[-1]
        if not netloc or not parts.hostname:
            return None
        # Проверяем, что порт (если указан) корректен.
        _ = parts.port
        scheme = parts.scheme or "http"
        out = {"server": f"{scheme}://{netloc}"}
        if parts.username is not None and parts.username != "":
            out["username"] = unquote(parts.username)
            out["password"] = unquote(parts.password or "")
        return out
    except Exception:
        return None


def assigned_proxy(email):
    """Прокси, закреплённый за аккаунтом (точное совпадение email, без регистра)."""
    data = None
    try:
        path = account_proxies_path()
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    want = (email or "").strip().lower()
    if not want:
        return None
    for key, value in data.items():
        if not isinstance(key, str) or key.startswith("_"):
            continue
        if key.strip().lower() == want and isinstance(value, str) and value.strip():
            return parse_proxy_url(value)
    return None


_ACCOUNT_PROXIES_COMMENT = "Постоянный прокси для каждого аккаунта (Webshare Static Residential)"


def _proxy_hostport(proxy_or_url):
    """host:port прокси (нижний регистр) для сравнения занятости; None если не разобрать."""
    try:
        if isinstance(proxy_or_url, dict):
            srv = proxy_or_url.get("server")
            if not isinstance(srv, str) or not srv.strip():
                return None
            url = srv.strip()
            if "://" not in url:
                url = "http://" + url
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
            if not host:
                return None
            port = parts.port or (443 if parts.scheme == "https" else 80)
            return f"{host}:{port}"
        if isinstance(proxy_or_url, str):
            parsed = parse_proxy_url(proxy_or_url)
            return _proxy_hostport(parsed) if parsed else None
    except Exception:
        return None
    return None


def _write_account_proxies_atomic(path, data):
    """Атомарно пишет account-proxies.json (temp в том же каталоге + fsync + replace, 600)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except Exception:
        pass
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp = path.parent / f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
                 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(str(tmp), 0o600)
        os.replace(str(tmp), str(path))
        try:
            os.chmod(str(path), 0o600)
        except Exception:
            pass
    except Exception:
        try:
            os.unlink(str(tmp))
        except Exception:
            pass
        raise


def _find_proxy_entry(data, email):
    """Находит запись email (без регистра) в словаре привязок -> (key, proxy|None)."""
    want = (email or "").strip().lower()
    if not isinstance(data, dict) or not want:
        return None, None
    for key, value in data.items():
        if not isinstance(key, str) or key.startswith("_"):
            continue
        if key.strip().lower() == want and isinstance(value, str) and value.strip():
            return key, parse_proxy_url(value)
    return None, None


def ensure_assigned_proxy(email):
    """Выдаёт аккаунту свободный прокси из proxies.json и навсегда сохраняет привязку.
    Возвращает dict прокси (parse_proxy_url) или None, если свободных нет/ошибка."""
    email = (email or "").strip()
    if not email:
        return None
    existing = assigned_proxy(email)
    if existing:
        return existing
    path = account_proxies_path()
    try:
        if not path.exists():
            _write_account_proxies_atomic(path, {"_comment": _ACCOUNT_PROXIES_COMMENT})
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as e:
        log(f"  не удалось прочитать/создать {path.name}: {str(e)[:120]}")
        return None
    if not isinstance(data, dict):
        log(f"  {path.name}: неожиданный формат (нужен объект) — прокси не закреплён")
        return None
    _, existing = _find_proxy_entry(data, email)
    if existing:
        return existing

    def pick_free(current_data, candidates):
        occupied = set()
        for key, value in current_data.items():
            if not isinstance(key, str) or key.startswith("_"):
                continue
            if key.strip().lower() == email.lower():
                continue
            hp = _proxy_hostport(value)
            if hp:
                occupied.add(hp)
        for cand in candidates:
            hp = _proxy_hostport(cand)
            if hp and hp not in occupied:
                return cand
        return None

    candidates = load_proxy_list()
    chosen = pick_free(data, candidates)
    if not chosen:
        log("  нет свободного прокси")
        return None
    url = proxy_url(chosen)
    if not url:
        log("  нет свободного прокси")
        return None

    # Гонка: перед записью перечитываем файл. Если email уже появился — берём его;
    # если выбранный прокси успел занять другой аккаунт — выбираем следующий свободный.
    try:
        fresh = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(fresh, dict):
            data = fresh
    except Exception:
        pass
    key, existing = _find_proxy_entry(data, email)
    if existing:
        return existing
    chosen = pick_free(data, candidates)
    if not chosen:
        log("  нет свободного прокси")
        return None
    url = proxy_url(chosen)
    if not url:
        log("  нет свободного прокси")
        return None
    new_data = dict(data)
    if "_comment" not in new_data:
        new_data["_comment"] = _ACCOUNT_PROXIES_COMMENT
    new_data[email] = url
    try:
        _write_account_proxies_atomic(path, new_data)
    except Exception as e:
        log(f"  не удалось сохранить привязку прокси: {str(e)[:120]}")
        return None
    log(f"  аккаунт новый — закреплён прокси {_proxy_hostport(chosen) or (chosen.get('server') or '')}")
    return parse_proxy_url(url)


def load_accounts():
    rows = []
    for line in (HERE / "accounts.txt").read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 3:
            rows.append({"email": parts[0], "password": parts[1], "secret": parts[2],
                         "phone": parts[3] if len(parts) > 3 else ""})
    return rows

def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        print(line.encode("ascii", "replace").decode(), flush=True)
    try:
        with _open_secure(LOGF, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass

def page_text(page, limit=300):
    try:
        return re.sub(r"\s+", " ", page.inner_text("body"))[:limit]
    except Exception:
        return "<no text>"

def _secure_screenshot(page, path):
    """Скриншот в файл с правами 0600 (не наследует umask 022)."""
    path = Path(path)
    # Предсоздаём файл безопасно (O_NOFOLLOW, 0600), затем пишем скриншот в него.
    with _open_secure(path, "w", encoding="utf-8"):
        pass
    try:
        page.screenshot(path=str(path))
    finally:
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass


def snap(page, tag):
    p = DEBUG / f"{tag}-{debug_suffix()}-{time.strftime('%H%M%S')}.png"
    try:
        _secure_screenshot(page, p)
        return p.name
    except Exception:
        return ""

def wait_for(page, sels, timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        for s in sels:
            try:
                loc = page.locator(s).first
                if loc.is_visible(timeout=300):
                    return loc, s
            except Exception:
                pass
        time.sleep(0.5)
    return None, None

def click_any(page, sels, timeout_s=0.4):
    for s in sels:
        try:
            loc = page.locator(s).first
            if loc.is_visible(timeout=int(timeout_s * 1000)):
                # кликабельность ждём недолго: заблокированная/закрытая кнопка
                # не должна вешать скрипт на 30 с на каждый селектор.
                loc.click(timeout=5000)
                return True
        except Exception:
            continue
    return False

def fill_verified(loc, value, log_fn):
    """Ввод с проверкой: fill иногда обрезает текст на react-формах.
    Если поле не получило значение целиком — перепечатываем посимвольно.
    Сравнение нечувствительно к форматированию (пробелы/дефисы/скобки)."""
    def norm(s):
        return re.sub(r"[\s\-().]", "", s or "")
    def current():
        try:
            return (loc.input_value() or "").strip()
        except Exception:
            return ""
    try:
        loc.fill(value)
        time.sleep(0.8)
        if norm(current()) == norm(value):
            return True
    except Exception:
        pass
    log_fn(f"  значение принято не полностью ({current()[:30]!r}) — перепечатываю")
    try:
        loc.click(timeout=3000)
        loc.press("Control+a")
        loc.press("Delete")
        loc.press_sequentially(value, delay=70)
        time.sleep(0.8)
    except Exception:
        pass
    return norm(current()) == norm(value)

BUTTONS = ['button[type="submit"]', 'button:has-text("Continue")', 'button:has-text("Sign in")',
           'button:has-text("Allow")', 'button:has-text("Approve")', 'button:has-text("Done")',
           'button:has-text("Confirm")']
TOTP_SELS = ['input[name="totp-code"]', 'input[autocomplete="one-time-code"]',
             'input[inputmode="numeric"]', 'input[name="code"]']
PHONE_SELS = ['input[type="tel"]', 'input[name="phone-number"]', 'input[name="phone"]',
              'input[autocomplete="tel"]', 'input[inputmode="tel"]']

# Код страны -> название для дропдауна OpenAI. Покрытие = все коды из
# fivesim_api.DIAL, иначе select_country выберет пустое имя и номер уйдёт не в ту страну.
COUNTRY_NAMES = {
    "+52": "Mexico", "+44": "United Kingdom", "+33": "France", "+46": "Sweden",
    "+30": "Greece", "+421": "Slovakia", "+48": "Poland", "+62": "Indonesia",
    "+63": "Philippines", "+855": "Cambodia", "+373": "Moldova", "+91": "India",
    "+1": "United States",
    "+93": "Afghanistan", "+355": "Albania", "+213": "Algeria", "+54": "Argentina",
    "+374": "Armenia", "+61": "Australia", "+43": "Austria", "+994": "Azerbaijan",
    "+973": "Bahrain", "+880": "Bangladesh", "+32": "Belgium", "+229": "Benin",
    "+591": "Bolivia", "+267": "Botswana", "+55": "Brazil", "+359": "Bulgaria",
    "+226": "Burkina Faso", "+257": "Burundi", "+237": "Cameroon",
    "+238": "Cape Verde", "+57": "Colombia", "+242": "Congo",
    "+506": "Costa Rica", "+385": "Croatia", "+357": "Cyprus", "+420": "Czech",
    "+45": "Denmark", "+593": "Ecuador", "+20": "Egypt",
    "+240": "Equatorial Guinea", "+372": "Estonia", "+251": "Ethiopia",
    "+358": "Finland", "+241": "Gabon", "+220": "Gambia", "+49": "Germany",
    "+233": "Ghana", "+502": "Guatemala", "+224": "Guinea", "+592": "Guyana",
    "+509": "Haiti", "+504": "Honduras", "+972": "Israel", "+39": "Italy",
    "+962": "Jordan", "+254": "Kenya", "+965": "Kuwait", "+856": "Laos",
    "+371": "Latvia", "+266": "Lesotho", "+231": "Liberia", "+370": "Lithuania",
    "+352": "Luxembourg", "+353": "Ireland", "+261": "Madagascar",
    "+265": "Malawi", "+60": "Malaysia", "+960": "Maldives",
    "+222": "Mauritania", "+230": "Mauritius", "+976": "Mongolia", "+382": "Montenegro",
    "+212": "Morocco", "+258": "Mozambique", "+264": "Namibia", "+977": "Nepal",
    "+31": "Netherlands", "+505": "Nicaragua", "+234": "Nigeria",
    "+389": "Macedonia", "+47": "Norway", "+92": "Pakistan", "+507": "Panama",
    "+595": "Paraguay", "+51": "Peru", "+351": "Portugal", "+40": "Romania",
    "+221": "Senegal", "+503": "El Salvador", "+381": "Serbia",
    "+232": "Sierra Leone", "+386": "Slovenia", "+27": "South Africa",
    "+34": "Spain", "+94": "Sri Lanka", "+597": "Suriname", "+268": "Swaziland",
    "+886": "Taiwan", "+255": "Tanzania", "+66": "Thailand", "+228": "Togo",
    "+216": "Tunisia", "+256": "Uganda", "+58": "Venezuela", "+84": "Vietnam",
    "+260": "Zambia",
}


def select_country(page, dial, log):
    """Выбрать страну в виджете телефона OpenAI (если код не +1).
    Выбор проверяется по тексту страницы: виджет иногда не принимает выбор
    с первой попытки (гонка с автоопределением страны по IP — прокси у нас
    все американские, виджет стартует с United States (+1))."""
    name = COUNTRY_NAMES.get(dial, "")
    want = f"(+{dial.lstrip('+')})"

    def widget_ok():
        try:
            return want in page_text(page, 400)
        except Exception:
            return False

    if widget_ok():
        return True
    # 1) нативный <select>
    try:
        for i in range(page.locator("select").count()):
            sel = page.locator("select").nth(i)
            opts = sel.locator("option")
            for j in range(opts.count()):
                t = opts.nth(j).inner_text() or ""
                if name and (name.lower() in t.lower() or dial in t):
                    sel.select_option(opts.nth(j).get_attribute("value") or t)
                    log(f"  страна выбрана: {name} (select)")
                    time.sleep(0.8)
                    if widget_ok():
                        return True
                    log("  виджет не принял выбор — пробую дропдаун")
                    break
    except Exception:
        pass
    # 2) кастомный дропдаун: кнопка с текущим кодом -> клик -> ввод названия страны
    try:
        btns = page.locator('button:has-text("+1"), button:has-text("United States")')
        if btns.count() > 0:
            btns.first.click(timeout=5000)
            time.sleep(1)
            page.keyboard.type(name, delay=60)
            time.sleep(1.5)
            page.keyboard.press("Enter")
            time.sleep(0.8)
            if widget_ok():
                log(f"  страна выбрана: {name} (дропдаун)")
                return True
            log(f"  дропдаун тоже не сработал ({name})")
    except Exception as e:
        log(f"  страна не выбрана ({name}): {str(e)[:80]} — ввожу номер как есть")
    return False


class TooManyPhoneRequests(Exception):
    """OpenAI: 'You've made too many phone verification requests' —
    нужно перезайти через другой прокси."""


CODE_SELS = ['input[autocomplete="one-time-code"]', 'input[name="code"]',
             'input[name="totp-code"]', 'input[inputmode="numeric"]']


def fivesim_ready():
    """5sim можно использовать: есть 5sim.json с api_key."""
    try:
        creds = json.loads((HERE / "5sim.json").read_text(encoding="utf-8-sig"))
        return bool(creds.get("api_key"))
    except Exception:
        return False


def _read_sms_code(path, t0):
    """Читает код из файла, если файл обновлён после старта ожидания.
    Принимает код разумной длины (CODE_MIN_LEN..CODE_MAX_LEN цифр)."""
    try:
        if not path.exists():
            return None
        if path.stat().st_mtime < t0 - 1:
            return None
        raw = path.read_text(encoding="utf-8-sig").strip()
        digits = re.sub(r"\D", "", raw)
        if CODE_MIN_LEN <= len(digits) <= CODE_MAX_LEN:
            return digits
        m = re.search(rf"\d{{{CODE_MIN_LEN},{CODE_MAX_LEN}}}", raw)
        return m.group(0) if m else None
    except Exception:
        return None


def wait_manual_code(page, log, timeout=300, email=None):
    """Ждёт код из sms-code-<email>.txt (или sms-code.txt для совместимости),
    либо пока браузер сам дойдёт до callback.
    Используется, когда номер вводится вручную / код приходит другим способом."""
    t0 = time.time()
    own = sms_file(email) if email else None
    while time.time() - t0 < timeout:
        for path in ([own, SMSF] if own and own != SMSF else [SMSF]):
            code = _read_sms_code(path, t0)
            if code:
                return code
        try:
            if "localhost:1455" in page.url and "code=" in page.url:
                log("  браузер сам дошёл до callback — перехвачу URL")
                return "__CALLBACK__"
        except Exception:
            pass
        time.sleep(2)
    return None


def _code_field(page):
    return _any_visible(page, CODE_SELS, timeout_ms=400)


def wait_5sim_sms(fivesim_api, order_id, timeout=150, log=print, page=None, tag=""):
    """Ждёт SMS через API 5sim; забирает код и завершает заказ (списывает оплату).
    Быстрый фейл: 'already in use' / 'too many phone verification' — сразу None/исключение.
    Если код ушёл в WhatsApp (виден экран ввода кода + 'whatsapp' на странице) —
    выбирает Text Message и просит код заново (до 2 раз). По таймауту — дамп страницы."""
    t0 = time.time()
    switches_left = 2
    last_whatsapp = 0.0
    while time.time() - t0 < timeout:
        st = fivesim_api.check(order_id)
        sms_list = st.get("sms") if isinstance(st, dict) else None
        if isinstance(sms_list, list):
            for m in sms_list:
                if not isinstance(m, dict):
                    continue
                raw_code = m.get("code")
                code = str(raw_code).strip() if raw_code is not None else ""
                text = m.get("text")
                text = text if isinstance(text, str) else (str(text) if text is not None else "")
                if not code:
                    mm = re.search(r"\b(\d{4,8})\b", text)
                    code = mm.group(1) if mm else ""
                if code:
                    text_masked = re.sub(r"\d{4,10}", "***", (text or "")[:80])
                    log(f"  5sim SMS получен: *** ({text_masked})")
                    try:
                        fivesim_api.finish(order_id)
                    except Exception as e:
                        log(f"  5sim finish: {str(e)[:80]}")
                    return code
        if page is not None:
            try:
                txt = page.inner_text("body").lower()
                if "too many phone verification" in txt:
                    raise TooManyPhoneRequests()
                if "already in use" in txt:
                    log("  OpenAI: номер уже используется — беру следующий сразу")
                    return None
                # WhatsApp-фолбэк: экран ввода кода виден и на странице упоминается WhatsApp.
                if "whatsapp" in txt and _code_field(page) and \
                        time.time() - last_whatsapp > 25 and switches_left > 0:
                    switches_left -= 1
                    last_whatsapp = time.time()
                    log("  код ушёл в WhatsApp — переключаю на Text Message и прошу заново")
                    _select_text_message(page, log)
                    click_any(page, BUTTONS + ['button:has-text("Send code")', 'button:has-text("Resend")',
                                               'button:has-text("Continue")', 'button:has-text("Try again")'])
                    time.sleep(2)
                    _dump(page, f"{tag}after-switch")
            except TooManyPhoneRequests:
                raise
            except Exception:
                pass
        time.sleep(5)
    _dump(page, f"{tag}timeout")
    return None


def _dump(page, tag):
    """Сохраняет скриншот + текст страницы в debug/ для разбора."""
    ts = time.strftime('%H%M%S')
    if page is None:
        return
    base = f"{tag}-{debug_suffix()}-{ts}"
    try:
        with _open_secure(DEBUG / f"{base}.txt", "w", encoding="utf-8") as f:
            f.write(page.inner_text("body")[:6000])
    except Exception:
        pass
    try:
        _secure_screenshot(page, DEBUG / f"{base}.png")
    except Exception:
        pass


def _toggle_state(page):
    """Диагностика переключателя 'Send code via': какие элементы найдены и их
    aria-checked/data-state/class — по этому видно, что реально выбрано."""
    try:
        return page.evaluate("""() => {
            const leaf = (re) => [...document.querySelectorAll('label,span,div,button,input')]
                .filter(e => re.test((e.textContent || e.value || '').trim())
                             && (e.textContent || '').trim().length < 30);
            const stateOf = (el) => {
                let n = el, d = 0;
                while (n && d < 5) {
                    if (n.getAttribute) {
                        const ac = n.getAttribute('aria-checked');
                        const ds = n.getAttribute('data-state');
                        if (ac !== null || ds !== null)
                            return n.tagName + '{ac=' + ac + ',ds=' + ds + '}';
                    }
                    n = n.parentElement; d++;
                }
                return el.tagName + '{cls=' + String(el.className || '').slice(0, 40) + '}';
            };
            const tm = leaf(/^text\\s+message$/i).map(stateOf);
            const wa = leaf(/^whatsapp$/i).map(stateOf);
            return JSON.stringify({tm: tm, wa: wa});
        }""")
    except Exception as e:
        return "<diag error: " + str(e)[:80] + ">"


def _select_text_message(page, log):
    """Выбирает 'Text Message' в переключателе 'Send code via'.
    В react-aria клик по тексту часто не переключает опцию — пробуем несколько
    стратегий (label/radio/текст/JS) и логируем состояние до и после."""
    try:
        if not page.locator('text=Text Message').first.is_visible(timeout=1200):
            return False
    except Exception:
        return False
    log(f"  переключатель ДО: {_toggle_state(page)}")
    for sel in ('label:has-text("Text Message")', '[role="radio"]:has-text("Text Message")',
                'text=Text Message'):
        try:
            loc = page.locator(sel).first
            if not loc.is_visible(timeout=800):
                continue
            try:
                loc.click(timeout=2500)
            except Exception:
                loc.click(force=True, timeout=2500)
            time.sleep(0.7)
            log(f"  клик по '{sel[:34]}' -> {_toggle_state(page)}")
        except Exception:
            continue
    # JS-фолбэк: кликаем сам элемент (и его label-родителя).
    try:
        page.evaluate("""() => {
            const el = [...document.querySelectorAll('label,span,div,button')]
                .find(e => e.children.length === 0
                           && /^text\\s+message$/i.test((e.textContent || '').trim()));
            if (el) { el.click(); if (el.parentElement) el.parentElement.click(); }
        }""")
        time.sleep(0.7)
    except Exception:
        pass
    log(f"  переключатель ПОСЛЕ: {_toggle_state(page)}")
    return True


def _any_visible(page, sels, timeout_ms=600):
    for s in sels:
        try:
            if page.locator(s).first.is_visible(timeout=timeout_ms):
                return True
        except Exception:
            pass
    return False


def _back_to_phone_form(page, log):
    """Возврат с экрана 'введите код' на форму телефона (go_back + ссылки back/change)."""
    for _ in range(3):
        try:
            page.go_back(timeout=8000)
            time.sleep(2)
            if _any_visible(page, PHONE_SELS):
                log("  вернулись к форме телефона (go_back)")
                return True
        except Exception:
            pass
        if click_any(page, ['text=Change phone number', 'text=Change phone',
                            'a:has-text("Back")', 'button:has-text("Back")',
                            '[aria-label="Back"]', 'button:has-text("Try again")'], 0.5):
            time.sleep(2)
            if _any_visible(page, PHONE_SELS):
                log("  вернулись к форме телефона (ссылка)")
                return True
    return False


def try_5sim(page, phone_loc, log):
    """Единственный путь верификации: платные номера 5sim (по рейтингу доставки).
    Покупает пачку (4) заранее — переключение мгновенное; лишние отменяет.
    'Too many phone verification' -> TooManyPhoneRequests (внешний код сменит прокси)."""
    try:
        import fivesim_api
    except ImportError:
        log("  fivesim_api.py не найден — пропускаю 5sim")
        return None
    # Пачка номеров покупается сразу, чтобы не терять время на покупку между попытками.
    stock = []
    for _ in range(4):
        try:
            o = fivesim_api.buy_number("openai", log)
        except Exception as e:
            log(f"  5sim: ошибка покупки номера: {str(e)[:100]}")
            break
        if not o or not isinstance(o, dict) or not o.get("id"):
            break
        stock.append(o)
    if not stock:
        log("  5sim: номера не куплены (нет в наличии или баланс)")
        return None
    active = list(stock)
    try:
        for attempt in range(1, len(stock) + 1):
            order = stock[attempt - 1]
            if order not in active:
                continue
            active.remove(order)
            oid, num = order.get("id"), order.get("phone") or ""
            try:
                dial, national = fivesim_api.split_phone(num)
            except Exception as e:
                log(f"  5sim: не удалось разобрать номер {num!r}: {str(e)[:80]}")
                try:
                    fivesim_api.cancel(oid)
                except Exception:
                    pass
                continue
            # Поле телефона перепроверяем каждую попытку — страница могла измениться.
            loc, _ = wait_for(page, PHONE_SELS, 10)
            if loc is None:
                log("  нет поля телефона — пробую вернуться к форме")
                if not _back_to_phone_form(page, log):
                    log("  не удалось вернуться к форме телефона")
                    break
                loc, _ = wait_for(page, PHONE_SELS, 10)
                if loc is None:
                    break
            try:
                if dial and dial != "+1":
                    # До двух заходов: select_country сам пробует select и дропдаун
                    # и проверяет результат по тексту страницы.
                    for _country_try in range(2):
                        if select_country(page, dial, log):
                            break
                        time.sleep(1)
                    # Выбор страны перерисовывает форму — старый локатор поля
                    # отмирает, перечитываем поле заново.
                    time.sleep(1)
                    loc2, _ = wait_for(page, PHONE_SELS, 10)
                    if loc2 is not None:
                        loc = loc2
                # Ввод телефона: кликом и посимвольно. fill() на этом виджете
                # иногда оседает в скрытом дубликате поля, а видимое остаётся
                # пустым — тогда форма отвечает 'Phone number required'.
                # Обязательно проверяем введённые цифры: виджет иногда обрезает
                # номер ('662 200 658' вместо 6682200658) — такой номер не отправляем.
                expected_digits = re.sub(r"\D", "", national or "")
                typed_ok = False
                got = ""
                for _input_try in range(3):
                    try:
                        loc.click(timeout=5000)
                    except Exception:
                        pass
                    try:
                        loc.press("Control+a")
                        loc.press("Delete")
                        loc.press_sequentially(national, delay=60)
                    except Exception as e:
                        log(f"  5sim: ошибка ввода {num}: {str(e)[:80]}")
                        time.sleep(0.5)
                        continue
                    time.sleep(0.6)
                    try:
                        got = (loc.input_value() or "").strip()
                    except Exception:
                        got = ""
                    if expected_digits and re.sub(r"\D", "", got) == expected_digits:
                        typed_ok = True
                        break
                    log(f"  телефон в поле не совпал: {got!r} (ожидалось {national}) — очищаю и ввожу заново")
                    time.sleep(0.3)
                if not typed_ok:
                    log(f"  5sim: не удалось корректно ввести {num} (в поле {got!r}) — отменяю номер")
                    try:
                        fivesim_api.cancel(oid)
                    except Exception:
                        pass
                    continue
                log(f"  телефон введён: {got!r} (ожидалось {national})")
            except Exception as e:
                log(f"  5sim: не смог ввести {num}: {str(e)[:80]}")
                try:
                    fivesim_api.cancel(oid)
                except Exception:
                    pass
                continue
            time.sleep(1)
            # Переключатель 'Send code via: Text Message / WhatsApp' — выбираем Text Message.
            _select_text_message(page, log)
            click_any(page, BUTTONS + ['button:has-text("Send code")', 'button:has-text("Send")',
                                        'button:has-text("Weiter")'])
            # Проверяем, что отправка действительно состоялась: должно появиться поле ввода кода.
            # Страница может быть на любом языке (итальянский и т.п.), поэтому ждём
            # появления поля, а не читаем англоязычные строки ошибки.
            _code_seen = False
            for _w in range(6):
                time.sleep(2)
                if _code_field(page):
                    _code_seen = True
                    break
            if not _code_seen:
                _dump(page, f"att{attempt}-sent")
                log(f"  форма не приняла телефон {num} — пробую следующий")
                try:
                    fivesim_api.cancel(oid)
                except Exception:
                    pass
                continue
            log(f"  попытка {attempt}/{len(stock)} (5sim): телефон {num}, жду SMS до 90 секунд")
            try:
                code = wait_5sim_sms(fivesim_api, oid, 90, log, page=page, tag=f"att{attempt}-")
            except TooManyPhoneRequests:
                try:
                    fivesim_api.cancel(oid)
                except Exception:
                    pass
                raise
            if code:
                return code
            log(f"  5sim: {num} не подошёл — отменяю и беру следующий")
            try:
                fivesim_api.cancel(oid)
            except Exception:
                pass
    finally:
        # Все неиспользованные заказы отменяем (деньги возвращаются).
        for order in active:
            try:
                fivesim_api.cancel(order.get("id"))
            except Exception:
                pass
    return None


def _check_deactivated(page, email, where=""):
    """Если OpenAI пишет, что аккаунт удалён/деактивирован — ставит метку и сразу выходит."""
    txt = page_text(page, 4000)
    if not is_deactivated_text(txt):
        return False
    try:
        write_deactivated_marker(email)
    except Exception as e:
        log(f"  не удалось записать метку деактивации: {e}")
    log("  АККАУНТ ЗАБЛОКИРОВАН/УДАЛЁН OpenAI — повторный вход бесполезен")
    try:
        tag = f"deactivated-{where}" if where else "deactivated"
        _dump(page, tag)
    except Exception:
        pass
    raise RuntimeError(f"ACCOUNT_DEACTIVATED: {email} ({where})")


_CAMOUFOX_PROXY_MARKER = "proxy.marker"


def _camoufox_profile_base_dir():
    """Базовый каталог постоянных профилей Camoufox (права 700)."""
    override = os.environ.get("CODEX_CAMOUFOX_PROFILE_DIR")
    base = Path(override).expanduser() if override else STATE_DIR / "camoufox-profiles"
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except Exception:
        pass
    st = os.lstat(base)
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError("каталог профилей Camoufox не является каталогом")
    return base


def _camoufox_profile_name(email):
    """Уникальное безопасное имя каталога профиля для полного email (без коллизий доменов)."""
    norm = (email or "").strip().lower()
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", norm).strip("._")[:80] or "account"
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]
    return f"{safe}-{digest}"


def _camoufox_proxy_hash(proxy):
    """sha256 нормализованного URL прокси; сами логин/пароль нигде не сохраняются."""
    proxy = proxy or {}
    server = str(proxy.get("server") or "").strip()
    if not server:
        raw = "none"
    else:
        try:
            norm_server = server if "://" in server else "http://" + server
            parts = urlsplit(norm_server)
            scheme = (parts.scheme or "http").lower()
            host = (parts.hostname or "").lower()
            port = parts.port or (443 if scheme == "https" else 80)
            auth = ""
            if proxy.get("username"):
                auth = "{}:{}@".format(
                    quote(str(proxy.get("username")), safe=""),
                    quote(str(proxy.get("password") or ""), safe=""),
                )
            raw = f"{scheme}://{auth}{host}:{port}"
        except Exception:
            raw = server
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _read_camoufox_proxy_marker(path):
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            return f.read(256).strip()
    except Exception:
        return None


def _write_camoufox_proxy_marker(profile_dir, value):
    path = profile_dir / _CAMOUFOX_PROXY_MARKER
    tmp = profile_dir / f".{_CAMOUFOX_PROXY_MARKER}.{os.getpid()}.tmp"
    try:
        os.unlink(str(tmp))
    except FileNotFoundError:
        pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(value + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(str(tmp), 0o600)
        os.replace(str(tmp), str(path))
        try:
            os.chmod(str(path), 0o600)
        except Exception:
            pass
    except Exception:
        try:
            os.unlink(str(tmp))
        except Exception:
            pass
        raise


def _clear_camoufox_profile_dir(profile_dir):
    """Удаляет только содержимое каталога профиля, не следуя по symlink."""
    for entry in os.scandir(profile_dir):
        if entry.is_symlink():
            os.unlink(entry.path)
        elif entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path)
        else:
            os.unlink(entry.path)


def prepare_camoufox_profile(email, proxy=None):
    """Готовит постоянный профиль аккаунта; при смене прокси очищает только его."""
    base = _camoufox_profile_base_dir()
    name = _camoufox_profile_name(email)
    profile_dir = base / name
    if profile_dir.parent != base or profile_dir.name != name or not name:
        raise RuntimeError("небезопасный путь профиля Camoufox")
    if profile_dir.parent.resolve(strict=True) != base.resolve(strict=True):
        raise RuntimeError("профиль Camoufox вне базового каталога")
    if os.path.lexists(profile_dir):
        st = os.lstat(profile_dir)
        if not stat.S_ISDIR(st.st_mode):
            raise RuntimeError("путь профиля Camoufox занят или является symlink")
        if st.st_uid != os.getuid():
            raise RuntimeError("профиль Camoufox принадлежит другому пользователю")
    else:
        os.mkdir(profile_dir, 0o700)
    try:
        os.chmod(profile_dir, 0o700)
    except Exception:
        pass
    want = _camoufox_proxy_hash(proxy)
    marker = profile_dir / _CAMOUFOX_PROXY_MARKER
    existing = _read_camoufox_proxy_marker(marker)
    has_entries = any(True for _ in os.scandir(profile_dir))
    if existing != want:
        if existing is None and has_entries:
            _clear_camoufox_profile_dir(profile_dir)
            log("  профиль Camoufox очищен: не найдена метка прокси")
        elif existing != want and existing is not None:
            _clear_camoufox_profile_dir(profile_dir)
            log("  профиль Camoufox очищен: привязка к прокси изменилась")
        _write_camoufox_proxy_marker(profile_dir, want)
    return profile_dir


def browser_login(url, acc, proc, proxy=None):
    from camoufox.sync_api import Camoufox
    global _CURRENT_EMAIL
    email, password, secret, phone = acc["email"], acc["password"], acc["secret"], acc.get("phone", "")
    _CURRENT_EMAIL = email
    proxy = proxy or PROXY
    proxy_cfg = None
    if proxy.get("server"):
        proxy_cfg = {"server": proxy["server"], "bypass": "localhost, 127.0.0.1, ::1"}
        if proxy.get("username"):
            proxy_cfg["username"] = proxy["username"]
            proxy_cfg["password"] = proxy["password"]
    profile_dir = prepare_camoufox_profile(email, proxy)
    with Camoufox(headless=False, humanize=True, i_know_what_im_doing=True, geoip=True,
                  proxy=proxy_cfg, persistent_context=True,
                  user_data_dir=str(profile_dir)) as browser:
        page = browser.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=90000)
        time.sleep(3)

        # 1. Email ( ярлык формы может перекрывать поле — кликаем мягко, пишем через fill)
        loc, sel = wait_for(page, ['input[type="email"]', 'input[name="email"]',
                                   'input[name="username"]', 'input[autocomplete="username"]'], 30)
        if not loc:
            raise RuntimeError(f"нет поля email | {snap(page,'email')}")
        try:
            loc.click(timeout=3000)
        except Exception:
            pass
        fill_verified(loc, email, log)
        time.sleep(1)
        click_any(page, BUTTONS)
        log(f"  email введён ({sel})")
        time.sleep(4)

        # 2. Пароль
        loc, _ = wait_for(page, ['input[type="password"]'], 30)
        if not loc:
            raise RuntimeError(f"нет поля пароля | URL={mask_url(page.url)} | {snap(page,'pwd')}")
        try:
            loc.click(timeout=3000)
        except Exception:
            pass
        fill_verified(loc, password, log)
        time.sleep(1)
        click_any(page, BUTTONS)
        log("  пароль введён")
        time.sleep(5)
        _check_deactivated(page, email, "after-pwd")

        # 3. TOTP с ретраями
        for attempt in range(4):
            loc, _ = wait_for(page, TOTP_SELS, 15)
            if not loc:
                break
            code = __import__("totp").totp(secret, time.time() + attempt * 30)
            try:
                loc.click(timeout=3000)
            except Exception:
                pass
            for ch in code:
                loc.press_sequentially(ch, delay=120)
            time.sleep(1)
            click_any(page, BUTTONS)
            log(f"  2FA *** введена (попытка {attempt+1})")
            time.sleep(5)
            _check_deactivated(page, email, "after-2fa")
            again, _ = wait_for(page, TOTP_SELS[:3], 3)
            if again is None:
                break
            txt = page_text(page).lower()
            if any(k in txt for k in ("incorrect", "invalid", "error", "not correct")):
                log(f"  2FA не принята ({_dump(page, '2fa')})")
                continue
            break

        # 4. Телефон (если OpenAI требует): бесплатный сервис приёмки SMS,
        #    номер не подошёл за 2 минуты — берём другой (до 4 попыток)
        loc, _ = wait_for(page, PHONE_SELS, 8)
        if loc is not None:
            code = None
            if phone:
                try:
                    loc.fill(phone)
                except Exception:
                    loc.click(force=True); loc.fill(phone)
                time.sleep(1)
                try:
                    tm = page.locator('text=Text Message').first
                    if tm.is_visible(timeout=1500):
                        tm.click(timeout=2000)
                        time.sleep(0.5)
                except Exception:
                    pass
                click_any(page, BUTTONS + ['button:has-text("Send code")', 'button:has-text("Send")',
                                                'button:has-text("Weiter")'])
                log(f"  телефон {phone} введён, жду SMS-код (или пока браузер сам дойдёт до callback)")
                code = wait_manual_code(page, log, 180, email=email)
            else:
                # Способ получения номера настраивается:
                # - есть 5sim.json с api_key -> автоматическая покупка номера через 5sim;
                # - нет -> ручной режим: номер вводится в браузере вручную, код кладётся в sms-code.txt.
                if fivesim_ready():
                    try:
                        code = try_5sim(page, loc, log)
                    except TooManyPhoneRequests:
                        raise
                    except Exception as e:
                        log(f"  5sim: сбой ({str(e)[:120]}) — перехожу в ручной режим")
                        code = None
                    if not code:
                        log("  5sim не дал код — ручной режим:")
                        log("  введите номер в браузере сами, получите код и положите его в sms-code.txt")
                        code = wait_manual_code(page, log, 300, email=email)
                else:
                    log("  5sim не настроен (нет 5sim.json с api_key) — ручной режим:")
                    log("  введите номер в браузере сами, получите код и положите его в sms-code.txt")
                    code = wait_manual_code(page, log, 300, email=email)
            if not code:
                raise RuntimeError("SMS-код не пришёл ни на один номер")
            if code != "__CALLBACK__":
                loc2, _ = wait_for(page, ['input[autocomplete="one-time-code"]', 'input[inputmode="numeric"]',
                                          'input[name="code"]', 'input[type="text"]'], 20)
                if not loc2:
                    raise RuntimeError(f"нет поля для SMS-кода | {snap(page,'sms')}")
                try:
                    loc2.click(force=True)
                except Exception:
                    pass
                for ch in code:
                    loc2.press_sequentially(ch, delay=120)
                time.sleep(1)
                click_any(page, BUTTONS)
                log("  SMS-код *** введён")
                time.sleep(5)
            for _p in ({SMSF, sms_file(email)}):
                try:
                    if _p.exists():
                        _p.unlink()
                except Exception:
                    pass

        # 5. Финал: ждём callback/успех, по пути кликаем consent
        t0 = time.time()
        while time.time() - t0 < 60:
            if "localhost:1455" in page.url:
                log(f"  браузер дошёл до callback: {mask_url(page.url)[:120]}")
                break
            _check_deactivated(page, email, "final")
            body = page_text(page, 1500).lower()
            if any(k in body for k in ("success", "you're signed in", "logged in", "all set", "continue to codex")):
                break
            if not click_any(page, ['button:has-text("Continue")', 'button:has-text("Allow")',
                                    'button:has-text("Approve")', 'button:has-text("Done")',
                                    'button[type="submit"]'], 0.3):
                time.sleep(2)
        time.sleep(4)
        if proc.poll() is None and "localhost:1455" in page.url and "code=" in page.url:
            try:
                proc.stdin.write((page.url + "\n").encode())
                proc.stdin.flush()
                log("  callback URL вставлен в stdin вручную")
            except Exception as e:
                log(f"  stdin write fail: {e}")
        log(f"  финал: URL={mask_url(page.url)[:120]} | {snap(page,'final')}")
        _dump(page, "final")

def main():
    filt = None
    proxy_flag = None  # нулевой индекс стартового прокси (--proxy=N, N — 1-based)
    force = False
    pos = []
    for a in sys.argv[1:]:
        if a.startswith("--proxy=") and a[8:].isdigit():
            proxy_flag = max(0, int(a[8:]) - 1)
        elif a == "--force":
            force = True
        else:
            pos.append(a)
    filt = pos[0].lower() if pos else None
    accounts = load_accounts()
    if filt:
        accounts = [a for a in accounts
                    if filt in a["email"].lower() or (filt.isdigit() and accounts.index(a) == int(filt) - 1)]
    if not accounts:
        log("нет подходящих аккаунтов")
        return 1
    env = os.environ.copy()
    if PROXY_URL:
        env["HTTPS_PROXY"] = env["HTTP_PROXY"] = PROXY_URL
        env["NO_PROXY"] = "localhost, 127.0.0.1, ::1"
    env["NODE_USE_ENV_PROXY"] = "1"
    ok = fail = 0
    proxies = load_proxy_list()
    global _CURRENT_EMAIL
    for i, acc in enumerate(accounts, 1):
        email = acc["email"]
        _CURRENT_EMAIL = email
        # Строго закреплённый за аккаунтом прокси (account-proxies.json) имеет приоритет
        # и не переопределяется --proxy=N / индексом. Иначе — как раньше: --proxy=N,
        # иначе ротация по индексу аккаунта.
        assigned = assigned_proxy(email)
        if assigned:
            proxy = assigned
            log(f"  привязка аккаунта: {email} -> прокси {_proxy_hostport(proxy) or proxy.get('server') or 'без прокси'}")
        else:
            proxy = ensure_assigned_proxy(email)
            if proxy is None:
                if not proxies:
                    log("  прокси не закреплён и свободных прокси нет — аккаунт пропущен")
                    fail += 1
                    continue
                base = proxy_flag if proxy_flag is not None else i - 1
                proxy = proxies[base % len(proxies)]
                log(f"  прокси не закреплён — временно {_proxy_hostport(proxy) or proxy.get('server') or 'без прокси'}")
        log(f"=== [{i}/{len(accounts)}] {email} | прокси {proxy.get('server') or 'без прокси'} ===")
        if marker_path(email).exists() and not force:
            log("  аккаунт помечен как заблокированный/удалённый OpenAI — пропускаю")
            fail += 1
            continue
        marker_before = marker_path(email).exists()
        outfile = HERE / f"login-{_safe_name(email)}.out.txt"
        if outfile.exists():
            try:
                outfile.unlink()
            except Exception:
                pass
        aenv = os.environ.copy()
        # node/CLI могут лежать в пользовательском каталоге, которого нет в PATH
        # (GUI запускается из .desktop с урезанным PATH) — добавляем типовые.
        _extra_bins = os.pathsep.join(
            os.path.expanduser(p)
            for p in ("~/.local/node/bin", "~/.local/npm/bin", "~/.local/bin", "~/.npm-global/bin")
        )
        _cur_path = aenv.get("PATH", "")
        aenv["PATH"] = f"{_cur_path}{os.pathsep}{_extra_bins}" if _cur_path else _extra_bins
        aurl = proxy_url(proxy)
        if aurl:
            aenv["HTTPS_PROXY"] = aenv["HTTP_PROXY"] = aurl
            aenv["NO_PROXY"] = "localhost, 127.0.0.1, ::1"
        aenv["NODE_USE_ENV_PROXY"] = "1"
        with _open_secure(outfile, "w", encoding="utf-8", errors="replace") as out_f:
            proc = subprocess.Popen("codex-multi-auth login --manual", shell=True, cwd=str(HERE),
                                    stdin=subprocess.PIPE, env=aenv,
                                    stdout=out_f,
                                    stderr=subprocess.STDOUT)
        url = None
        t0 = time.time()
        while time.time() - t0 < 60:
            if outfile.exists():
                txt = outfile.read_text(encoding="utf-8", errors="replace")
                m = re.search(r"Go to:\s*(https://\S+)", txt)
                if m:
                    url = m.group(1)
                    break
            time.sleep(1)
        if not url:
            txt = outfile.read_text(encoding="utf-8", errors="replace") if outfile.exists() else ""
            log(f"  НЕ НАЙДЕН OAuth URL. Вывод: {txt[:400]}")
            fail += 1
            stop_login_proc(proc)
            continue
        log(f"  OAuth URL получен, вожу браузер...")
        deactivated = False
        try:
            # Одна попытка браузерного входа через выбранный прокси, без перебора других.
            browser_login(url, acc, proc, proxy)
        except TooManyPhoneRequests:
            log("  OpenAI: слишком много phone-верификаций с этого IP — прокси аккаунта не меняю, аккаунт пропущен")
            fail += 1
            stop_login_proc(proc)
            continue
        except Exception as e:
            log(f"  ОШИБКА браузера: {e}")
            if "ACCOUNT_DEACTIVATED" in str(e) or (not marker_before and marker_path(email).exists()):
                deactivated = True
                log("  аккаунт заблокирован/удалён OpenAI — другие прокси не помогут")
            else:
                fail += 1
                stop_login_proc(proc)
                continue
        if deactivated:
            stop_login_proc(proc)
            fail += 1
            log("  АККАУНТ ЗАБЛОКИРОВАН/УДАЛЁН OpenAI — вход прекращён")
            continue
        t0 = time.time()
        while time.time() - t0 < 150:
            if proc.poll() is not None:
                break
            time.sleep(2)
        if proc.poll() is None:
            # Не даём login --manual висеть и держать порт 1455.
            stop_login_proc(proc)
        txt = outfile.read_text(encoding="utf-8", errors="replace") if outfile.exists() else ""
        exit_code = proc.poll()
        if exit_code == 0 or ("success" in txt.lower() and "failed" not in txt.lower()):
            ok += 1
            log(f"  УСПЕХ (exit={exit_code}): {txt[-300:]}")
        else:
            fail += 1
            log(f"  ПРОБЛЕМА (exit={exit_code}): {txt[-400:]}")
    log(f"=== ИТОГ: успех {ok}, проблем {fail} ===")
    return 0 if fail == 0 and ok == len(accounts) else 1

if __name__ == "__main__":
    sys.exit(main())
