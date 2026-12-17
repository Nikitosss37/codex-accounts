# totp.py — генератор 2FA-кодов (TOTP, RFC 6238) из секретов аккаунтов.
# Использование:
#   py totp.py            — все аккаунты из accounts.txt
#   py totp.py <часть.email> — только подходящий аккаунт
# Формат accounts.txt: одна строка на аккаунт — email | пароль | TOTP-секрет
import base64, hashlib, hmac, struct, sys, time, os

HERE = os.path.dirname(os.path.abspath(__file__))
ACCOUNTS = os.path.join(HERE, "accounts.txt")

def load_accounts():
    rows = []
    if not os.path.exists(ACCOUNTS):
        return rows
    with open(ACCOUNTS, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 3:
                rows.append({"email": parts[0], "password": parts[1], "secret": parts[2]})
    return rows

def totp(secret: str, for_time: float | None = None) -> str:
    s = "".join(secret.strip().upper().split()).replace("=", "")
    s += "=" * ((8 - len(s) % 8) % 8)
    key = base64.b32decode(s)
    t = int(for_time if for_time is not None else time.time())
    counter = struct.pack(">Q", t // 30)
    h = hmac.new(key, counter, hashlib.sha1).digest()
    o = h[-1] & 0x0F
    code = (struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{code:06d}"

def main():
    filt = sys.argv[1] if len(sys.argv) > 1 else None
    rows = load_accounts()
    if not rows:
        print(f"Нет аккаунтов в {ACCOUNTS}. Формат строки: email | пароль | TOTP-секрет")
        return
    now = int(time.time())
    for r in rows:
        if filt and filt.lower() not in r["email"].lower():
            continue
        cur = totp(r["secret"], now)
        nxt = totp(r["secret"], now + 30)
        left = 30 - (now % 30)
        print(f"{r['email']}: текущий={cur} (ещё {left} с), следующий={nxt}")

if __name__ == "__main__":
    main()
