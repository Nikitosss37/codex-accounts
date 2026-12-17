# Рисует значок приложения: assets/icon.png (1024), assets/icon-256.png (окно) и assets/app.ico (exe).
# Запуск: py assets/make_icon.py
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

HERE = Path(__file__).parent
S = 1024  # рисуем крупно, потом уменьшаем — так края гладкие


def squircle_mask(size, inset, n=5.0):
    """Маска суперэллипса (скруглённый квадрат как у значков Apple)."""
    big = size * 4
    mask = Image.new("L", (big, big), 0)
    d = ImageDraw.Draw(mask)
    r = (big - 2 * inset * 4) / 2
    c = big / 2
    pts = []
    steps = 720
    import math

    for i in range(steps):
        t = 2 * math.pi * i / steps
        ct, st = math.cos(t), math.sin(t)
        x = c + r * (abs(ct) ** (2 / n)) * (1 if ct >= 0 else -1)
        y = c + r * (abs(st) ** (2 / n)) * (1 if st >= 0 else -1)
        pts.append((x, y))
    d.polygon(pts, fill=255)
    return mask.resize((size, size), Image.LANCZOS)


def vertical_gradient(size, top, bottom):
    img = Image.new("RGB", (1, size))
    for y in range(size):
        t = y / (size - 1)
        img.putpixel((0, y), tuple(round(a + (b - a) * t) for a, b in zip(top, bottom)))
    return img.resize((size, size))


def rounded(draw, box, radius, fill):
    draw.rounded_rectangle(box, radius=radius, fill=fill)


def main():
    inset = 40
    mask = squircle_mask(S, inset)

    # Фон: системный синий сверху, индиго снизу.
    bg = vertical_gradient(S, (64, 156, 255), (88, 86, 214)).convert("RGBA")
    # Мягкий блик в верхней половине.
    glow = Image.new("L", (S, S), 0)
    ImageDraw.Draw(glow).ellipse((-S * 0.2, -S * 0.75, S * 1.2, S * 0.45), fill=46)
    glow = glow.filter(ImageFilter.GaussianBlur(60))
    bg = Image.composite(Image.new("RGBA", (S, S), (255, 255, 255, 255)), bg, glow)

    layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    # Две карточки сзади — «стопка аккаунтов».
    rounded(d, (272, 268, 752, 388), 44, (255, 255, 255, 70))
    rounded(d, (232, 338, 792, 478), 50, (255, 255, 255, 120))

    # Тень под передней карточкой.
    shadow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle((196, 448, 828, 760), radius=64, fill=(20, 20, 70, 110))
    shadow = shadow.filter(ImageFilter.GaussianBlur(28))

    front = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    f = ImageDraw.Draw(front)
    rounded(f, (192, 418, 832, 738), 64, (255, 255, 255, 255))
    # Аватар.
    f.ellipse((246, 488, 366, 608), fill=(10, 132, 255, 255))
    # Строки имени и почты.
    rounded(f, (402, 502, 640, 538), 18, (44, 44, 46, 235))
    rounded(f, (402, 562, 588, 590), 14, (142, 142, 147, 200))
    # Полоска лимита.
    rounded(f, (246, 652, 778, 680), 14, (229, 229, 234, 255))
    rounded(f, (246, 652, 566, 680), 14, (48, 209, 88, 255))
    # Кольцо-таймер кода справа.
    ring = (668, 488, 778, 598)
    f.ellipse(ring, outline=(229, 229, 234, 255), width=16)
    f.arc(ring, start=-90, end=180, fill=(10, 132, 255, 255), width=16)

    icon = Image.alpha_composite(bg, layer)
    icon = Image.alpha_composite(icon, shadow)
    icon = Image.alpha_composite(icon, front)

    # Тонкая светлая кромка сверху — свет на материале.
    edge = Image.new("RGBA", (S, S), (255, 255, 255, 0))
    inner = squircle_mask(S, inset + 6)
    rim = ImageChops.subtract(mask, inner)
    top_fade = vertical_gradient(S, (90, 90, 90), (0, 0, 0)).convert("L")
    edge.putalpha(ImageChops.multiply(rim, top_fade))
    icon = Image.alpha_composite(icon, edge)

    icon.putalpha(ImageChops.multiply(icon.getchannel("A"), mask))

    icon.save(HERE / "icon.png")
    icon.resize((256, 256), Image.LANCZOS).save(HERE / "icon-256.png")
    icon.save(HERE / "app.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])


if __name__ == "__main__":
    main()
