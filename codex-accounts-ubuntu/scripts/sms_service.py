# sms_service.py — бесплатный приём SMS-кодов через receive-smss.com (скрейп через camoufox).
# get_number(browser) -> национальный номер США (цифры без +1), страница номера открыта для опроса
# wait_code(page, timeout, log) -> "123456" или None (страница номера обновляется)
import re, time

BASE = "https://receive-smss.com"

def get_number(browser, log=print, exclude=()):
    page = browser.new_page()
    page.goto(BASE + "/united-states/", timeout=60000)
    time.sleep(4)
    html = page.content()
    nums = []
    for n in re.findall(r'/sms/(\d{10,12})/', html):
        if n not in nums:
            nums.append(n)
    if not nums:
        raise RuntimeError("не нашёл номеров на receive-smss.com/united-states/")
    fresh = [n for n in nums if n not in exclude]
    if not fresh:
        raise RuntimeError("на receive-smss.com все найденные номера уже исключены")
    chosen = fresh[0]
    # Код страны +1 отделяем только у 11-значного номера (1 + 10 цифр):
    # 10-значный национальный номер сам может начинаться с 1.
    national = chosen[1:] if len(chosen) == 11 and chosen.startswith("1") else chosen
    log(f"  сервис: номер +{chosen}")
    page.goto(f"{BASE}/sms/{chosen}/", timeout=60000)
    time.sleep(2)
    return national, page

def _parse_messages(html):
    """[(текст, время-описание)] из блоков сообщений страницы номера."""
    blocks = re.split(r'(?i)Message\b', html)
    out = []
    for b in blocks[1:]:
        text = re.sub(r'<[^>]+>', ' ', b)
        text = re.sub(r'\s+', ' ', text).strip()[:300]
        tm = re.search(r'Time\s*</[^>]+>\s*<[^>]*>\s*([^<]{1,60})', b)
        out.append((text, tm.group(1).strip() if tm else ""))
    return out

def _current_messages(html):
    return [t for t, _ in _parse_messages(html)]

def wait_code(page, timeout=300, log=print):
    """Обновляет страницу номера и ищет ТОЛЬКО новое SMS (пришедшее после старта),
    чтобы не схватить чужой код с общего номера."""
    baseline = set()
    try:
        baseline = set(_current_messages(page.content()))
    except Exception:
        pass
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            page.reload(timeout=60000)
            time.sleep(2)
            html = page.content()
        except Exception as e:
            log(f"  опрос сервиса: {e}")
            time.sleep(10)
            continue
        for text, when in _parse_messages(html):
            if text in baseline:
                continue
            low = text.lower()
            for m in re.finditer(r'\b(\d{6})\b', text):
                if any(k in low for k in ("openai", "chatgpt", "codex")):
                    log(f"  SMS OpenAI: {text[:120]} ({when})")
                    return m.group(1)
            # без ключевых слов — любой код 4-8 цифр в свежем сообщении
            if re.match(r'\s*(\d+)\s*second', when or "") and int(re.match(r'\s*(\d+)', when).group(1)) <= 30:
                log(f"  свежее SMS: {text[:120]} ({when})")
                mm = re.search(r'\b(\d{4,8})\b', text)
                return mm.group(1) if mm else None
        time.sleep(10)
    return None
