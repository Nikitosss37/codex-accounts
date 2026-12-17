# fivesim_api.py — работа с API 5sim.net (покупка номеров и приём SMS).
# Ключ и прокси читаются из 5sim.json / proxy.json, в коде ничего не хардкодится.
import json
import re
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).parent


def _load_json(path):
    """Прочитать JSON-объект из файла; при отсутствии/ошибке вернуть {}."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        print(f"fivesim_api: не удалось прочитать {path.name}: {e}", file=sys.stderr)
        return {}
    if not isinstance(data, dict):
        print(f"fivesim_api: {path.name} должен содержать JSON-объект", file=sys.stderr)
        return {}
    return data


# 5sim.json и proxy.json оба необязательны на импорте: нет ключа — модуль живой,
# но покупки будут падать с понятной ошибкой; нет прокси — идём напрямую.
Creds = _load_json(HERE / "5sim.json")
API_KEY = Creds.get("api_key", "")
_pj = _load_json(HERE / "proxy.json")
if _pj.get("server"):
    _rest = _pj["server"].split("://", 1)[-1]
    if _pj.get("username"):
        _user = quote(str(_pj["username"]), safe="")
        _password = quote(str(_pj.get("password", "")), safe="")
        _PROXY = f"http://{_user}:{_password}@{_rest}"
    else:
        _PROXY = f"http://{_rest}"
    OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({"http": _PROXY, "https": _PROXY}))
else:
    OPENER = urllib.request.build_opener()

BASE = "https://5sim.net/v1"
# Cloudflare (error 1010) блокирует запросы без браузерного User-Agent.
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# Коды стран 5sim -> телефонный код (для ввода в форму OpenAI).
# Покрыты все страны из /guest/prices — иначе candidates() вернёт страну,
# а split_phone не сможет определить её код. Страны +1 (НАНП) — как "+1":
# в форме OpenAI набор "страна +1" и 10-значный национальный номер работает.
DIAL = {
    "afghanistan": "+93", "albania": "+355", "algeria": "+213", "argentina": "+54",
    "armenia": "+374", "australia": "+61", "austria": "+43", "azerbaijan": "+994",
    "bahrain": "+973", "bangladesh": "+880", "barbados": "+1", "belgium": "+32",
    "benin": "+229", "bolivia": "+591", "botswana": "+267", "brazil": "+55",
    "bulgaria": "+359", "burkinafaso": "+226", "burundi": "+257", "cambodia": "+855",
    "cameroon": "+237", "capeverde": "+238", "colombia": "+57", "congo": "+242",
    "costarica": "+506", "croatia": "+385", "cyprus": "+357", "czech": "+420",
    "denmark": "+45", "ecuador": "+593", "egypt": "+20", "england": "+44",
    "equatorialguinea": "+240", "estonia": "+372", "ethiopia": "+251",
    "finland": "+358", "france": "+33", "gabon": "+241", "gambia": "+220",
    "germany": "+49", "ghana": "+233", "greece": "+30", "guatemala": "+502",
    "guinea": "+224", "guyana": "+592", "haiti": "+509", "honduras": "+504",
    "india": "+91", "indonesia": "+62", "ireland": "+353", "israel": "+972",
    "italy": "+39", "jamaica": "+1", "jordan": "+962", "kenya": "+254",
    "kuwait": "+965", "laos": "+856", "latvia": "+371", "lesotho": "+266",
    "liberia": "+231", "lithuania": "+370", "luxembourg": "+352",
    "madagascar": "+261", "malawi": "+265", "malaysia": "+60", "maldives": "+960",
    "mauritania": "+222", "mauritius": "+230", "mexico": "+52", "moldova": "+373",
    "mongolia": "+976", "montenegro": "+382", "morocco": "+212",
    "mozambique": "+258", "namibia": "+264", "nepal": "+977",
    "netherlands": "+31", "nicaragua": "+505", "nigeria": "+234",
    "northmacedonia": "+389", "norway": "+47", "pakistan": "+92",
    "panama": "+507", "paraguay": "+595", "peru": "+51", "philippines": "+63",
    "poland": "+48", "portugal": "+351", "romania": "+40", "saintlucia": "+1",
    "salvador": "+503", "senegal": "+221", "serbia": "+381",
    "sierraleone": "+232", "slovakia": "+421", "slovenia": "+386",
    "southafrica": "+27", "spain": "+34", "srilanka": "+94", "suriname": "+597",
    "swaziland": "+268", "sweden": "+46", "taiwan": "+886", "tanzania": "+255",
    "thailand": "+66", "togo": "+228", "tunisia": "+216", "uganda": "+256",
    "usa": "+1", "united+states": "+1", "venezuela": "+58", "vietnam": "+84",
    "zambia": "+260",
}

# Префиксы для split_phone: все коды из DIAL, длиннейшие первыми
# (иначе '+420' мог бы схлопнуться в более короткий префикс).
_PREFIXES = sorted({v.lstrip("+") for v in DIAL.values()}, key=len, reverse=True)


def req(path, timeout=40, retries=3):
    """GET-запрос с ретраями на сетевые сбои. JSON возвращается dict'ом;
    при tekstovom otvete (napr. 'no free phones') — strokoy."""
    last = None
    for i in range(retries):
        try:
            r = urllib.request.Request(BASE + path, headers={
                "Authorization": "Bearer " + API_KEY, "Accept": "application/json",
                "User-Agent": UA})
            with OPENER.open(r, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", "replace").strip()
            try:
                return json.loads(body)
            except ValueError:
                return body
        except Exception as e:
            last = e
            if i < retries - 1:
                time.sleep(2 + i * 2)
    raise last


def profile():
    return req("/user/profile")


def prices():
    return req("/guest/prices")


def candidates(service="openai", min_count=100, max_cost=1.5):
    """Варианты покупки (страна, оператор, цена) из ВСЕХ стран, отсортированные
    по реальной успешности доставки SMS (rate720 — % доставок за 30 дней,
    тай-брейк — цена). Такими данными 5sim делится открыто в /guest/prices."""
    data = prices()
    out = []
    if not isinstance(data, dict):
        return []
    for country, svcs in data.items():
        if not isinstance(svcs, dict):
            continue
        svc = svcs.get(service)
        if not isinstance(svc, dict):
            continue
        for operator, info in svc.items():
            if not isinstance(info, dict):
                continue
            try:
                raw_cost = info.get("cost") or 0
                raw_count = info.get("count") or 0
                raw_rate = info.get("rate720") or info.get("rate") or 0
                if isinstance(raw_cost, bool) or isinstance(raw_count, bool) or isinstance(raw_rate, bool):
                    continue
                cost = float(raw_cost)
                count = int(raw_count)
                rate = float(raw_rate)
            except (TypeError, ValueError):
                continue
            if cost and count >= min_count and cost <= max_cost:
                out.append((-rate, cost, str(country), str(operator)))
    out.sort()
    return [(c, o, cost) for _, cost, c, o in out]


def buy(country, service="openai", operator="any"):
    """Покупка номера. Возвращает dict заказа (id, phone, ...) или строку-ошибку."""
    # Покупка неидемпотентна: не повторяем запрос после таймаута/сетевой ошибки,
    # чтобы не купить номер дважды.
    return req(f"/user/buy/activation/{country}/{operator}/{service}", retries=1)


def buy_number(service="openai", log=print, max_tries=10):
    """Купить номер: пробует варианты по цене, пока не попадёт ('no free phones'
    бывает из-за устаревшего списка). Возвращает dict заказа с id и phone, либо None."""
    if not API_KEY:
        log("  5sim: нет api_key в 5sim.json")
        return None
    try:
        cands = candidates(service)[:max_tries]
    except Exception as e:
        log(f"  5sim: не удалось получить список стран ({str(e)[:80]})")
        return None
    if not cands:
        log("  5sim: нет товаров для " + service)
        return None
    for country, operator, cost in cands:
        try:
            res = buy(country, service, operator)
        except Exception as e:
            log(f"  5sim: {country}/{operator} — сетевая ошибка ({str(e)[:60]}), пробую следующий")
            continue
        if isinstance(res, dict) and res.get("id"):
            log(f"  5sim: куплен номер {res.get('phone')} за ${cost:.2f} ({country}/{operator})")
            return res
        log(f"  5sim: {country}/{operator} не сработал ({str(res)[:60]}), пробую следующий")
    return None


def check(order_id):
    """Статус заказа: 'waiting_sms' или {'status':..., 'sms': [{'code':...,'text':...}] }."""
    try:
        return req(f"/user/check/{order_id}")
    except Exception as e:
        return {"error": str(e)[:200]}


def finish(order_id):
    """Забрать SMS окончательно (списывает деньги, если ждали)."""
    return req(f"/user/finish/{order_id}")


def cancel(order_id):
    """Отмена заказа (деньги возвращаются на баланс)."""
    return req(f"/user/cancel/{order_id}")


def split_phone(phone):
    """'+628123456789' -> ('+62', '8123456789'). Длиннейшие префиксы первыми."""
    digits = re.sub(r"\D", "", str(phone or ""))
    for prefix in _PREFIXES:
        if digits.startswith(prefix):
            return "+" + prefix, digits[len(prefix):]
    if digits.startswith("1"):
        return "+1", digits[1:]
    return "", digits


if __name__ == "__main__":
    import sys, time
    print("профиль:", json.dumps(profile(), ensure_ascii=False))
    if "--buy" in sys.argv:
        o = buy_number(log=print)
        if not o:
            print("номер не куплен")
            sys.exit(1)
        oid = o.get("id")
        print("чек первым:", json.dumps(check(oid), ensure_ascii=False)[:200])
        for i in range(12):
            st = check(oid)
            print(f"чек {i}:", json.dumps(st, ensure_ascii=False)[:200])
            if isinstance(st, dict) and st.get("sms"):
                print("FINISH:", json.dumps(finish(oid), ensure_ascii=False)[:200])
                break
            time.sleep(10)
        else:
            print("cancel:", json.dumps(cancel(oid), ensure_ascii=False)[:200])