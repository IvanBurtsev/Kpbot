"""Сборка «живого» цикла для лендинга: реальные экраны kpbot + подписи.

Без ffmpeg: кадры рисуются Pillow и собираются в анимированный WebP.
Запуск: python landing/build_loop.py
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"
W, H = 1000, 625
FPS = 12
FADE = 8  # кадров на переход
HOLD = 22  # кадров на сцену

BG = (15, 26, 46)
FG = (232, 238, 248)
MUTED = (148, 163, 184)
GOLD = (242, 193, 78)

SCENES = [
    (ASSETS / "zayavka-crop.png", "Письмо с заявкой"),
    (ASSETS / "kp-crop.png", "КП: цены и НДС 22 %"),
    (ASSETS / "invoice-crop.png", "Счёт проведён в 1С"),
]


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = "seguisb.ttf" if bold else "segoeui.ttf"
    path = Path("C:/Windows/Fonts") / name
    return ImageFont.truetype(str(path), size)


CAPTION = font(38, bold=True)
SMALL = font(20)
LOGO = font(22, bold=True)


def fit(image: Image.Image, box_w: int, box_h: int) -> Image.Image:
    """Вписывает документ в рамку с сохранением пропорций."""
    ratio = min(box_w / image.width, box_h / image.height)
    size = (max(1, int(image.width * ratio)), max(1, int(image.height * ratio)))
    return image.resize(size, Image.LANCZOS)


def scene_frame(index: int, zoom: float) -> Image.Image:
    path, caption = SCENES[index]
    canvas = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(canvas)

    # шапка-браузер
    draw.rounded_rectangle((40, 28, W - 40, H - 96), radius=14, fill=(17, 29, 51), outline=(30, 43, 69))
    for i, color in enumerate(((42, 58, 88), (42, 58, 88), (42, 58, 88))):
        draw.ellipse((58 + i * 18, 42, 68 + i * 18, 52), fill=color)
    draw.text((112, 40), "kpbot", font=SMALL, fill=MUTED)

    # документ
    image = Image.open(path).convert("RGB")
    area_w, area_h = W - 120, H - 200
    scaled = fit(image, area_w, area_h)
    zoomed_w = int(scaled.width * zoom)
    zoomed_h = int(scaled.height * zoom)
    scaled = scaled.resize((zoomed_w, zoomed_h), Image.LANCZOS)
    x = 40 + (W - 80 - scaled.width) // 2
    y = 70 + (area_h - scaled.height) // 2
    y = max(76, min(y, H - 110 - scaled.height))
    canvas.paste(scaled, (x, y))

    # подпись
    draw.rectangle((40, H - 96, W - 40, H - 40), fill=(11, 18, 32))
    draw.ellipse((58, H - 76, 70, H - 64), fill=GOLD)
    draw.text((84, H - 82), caption, font=CAPTION, fill=FG)
    draw.text((W - 236, H - 76), "демо · реальные экраны", font=SMALL, fill=MUTED)
    return canvas


def main() -> None:
    frames: list[Image.Image] = []
    for index in range(len(SCENES)):
        for step in range(HOLD):
            zoom = 1.0 + 0.05 * (step / max(1, HOLD - 1))
            frames.append(scene_frame(index, zoom))

    # кроссфейд между сценами
    blended: list[Image.Image] = []
    for index in range(len(SCENES)):
        start = index * HOLD
        scene = frames[start:start + HOLD]
        blended.extend(scene)
        nxt = frames[((index + 1) % len(SCENES)) * HOLD]
        for step in range(1, FADE + 1):
            blended.append(Image.blend(scene[-1], nxt, step / (FADE + 1)))

    poster = blended[0]
    poster.save(ASSETS / "demo-poster.png", optimize=True)
    blended[0].save(
        ASSETS / "demo-loop.webp",
        save_all=True,
        append_images=blended[1:],
        duration=int(1000 / FPS),
        loop=0,
        quality=62,
        method=4,
    )
    print("frames:", len(blended))
    print("webp:", (ASSETS / "demo-loop.webp").stat().st_size // 1024, "КБ")
    print("poster:", (ASSETS / "demo-poster.png").stat().st_size // 1024, "КБ")


if __name__ == "__main__":
    main()
