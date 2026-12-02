"""Сборка обзорного ролика лендинга из реальных экранов kpbot (MP4, H.264).

Без актёров и монтажных ускорений: те же экраны, что в сервисе, с подписями.
Нужен ffmpeg в PATH или FFMPEG_PATH.
Запуск: python landing/build_video.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"
W, H = 1280, 800
FPS = 25
SCENE_FRAMES = 280
FADE_FRAMES = 20
ENTRY_FRAMES = 34

BG = (15, 26, 46)
PANEL = (17, 29, 51)
LINE = (30, 43, 69)
FG = (232, 238, 248)
MUTED = (148, 163, 184)
GOLD = (242, 193, 78)

SCENES = [
    (ASSETS / "zayavka-crop.png", "Письмо с заявкой: строки разобраны"),
    (ASSETS / "kp-crop.png", "КП: цены по прайсу, НДС 22 %"),
    (ASSETS / "invoice-crop.png", "Счёт создан и проведён в 1С"),
    (ASSETS.parent.parent / "presentation" / "shots" / "app" / "05-prices.png",
     "Прайс и остатки — из 1С"),
    (ASSETS.parent.parent / "presentation" / "shots" / "app" / "09-admin.png",
     "Админка: почта, 1С, роли, журнал"),
    (ASSETS.parent.parent / "presentation" / "shots" / "app" / "08-report.png",
     "Отчёт: заявки, время, доля без человека"),
]


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = "seguisb.ttf" if bold else "segoeui.ttf"
    return ImageFont.truetype(str(Path("C:/Windows/Fonts") / name), size)


CAPTION = font(40, bold=True)
SMALL = font(20)
TITLE = font(58, bold=True)
SUB = font(28)


def fit(image: Image.Image, box_w: int, box_h: int) -> Image.Image:
    ratio = min(box_w / image.width, box_h / image.height)
    return image.resize(
        (max(1, int(image.width * ratio)), max(1, int(image.height * ratio))),
        Image.LANCZOS,
    )


def title_frame(subtitle: str) -> Image.Image:
    canvas = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((64, 90, 200, 226), radius=28, fill=GOLD)
    draw.text((105, 115), "k", font=font(80, True), fill=BG)
    draw.text((64, 300), "kpbot", font=TITLE, fill=FG)
    draw.text((64, 390), subtitle, font=SUB, fill=MUTED)
    draw.rectangle((64, 470, 260, 476), fill=GOLD)
    return canvas


def scene_frame(
    path: Path,
    caption: str,
    zoom: float,
    *,
    dx: int = 0,
    dy: int = 0,
    opacity: float = 1.0,
) -> Image.Image:
    canvas = Image.new("RGB", (W, H), BG)
    card = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(card)
    draw.rounded_rectangle((44, 34, W - 44, H - 108), radius=16, fill=PANEL, outline=LINE)
    for i in range(3):
        draw.ellipse((66 + i * 22, 52, 78 + i * 22, 64), fill=(42, 58, 88))
    draw.text((140, 48), "kpbot", font=SMALL, fill=MUTED)

    image = Image.open(path).convert("RGB")
    area_w, area_h = W - 140, H - 230
    scaled = fit(image, area_w, area_h)
    scaled = scaled.resize(
        (int(scaled.width * zoom), int(scaled.height * zoom)), Image.LANCZOS
    )
    x = 44 + (W - 88 - scaled.width) // 2
    y = 86 + max(0, (area_h - scaled.height) // 2)
    card.paste(scaled, (x, y))

    draw.rectangle((44, H - 154, W - 44, H - 92), fill=(11, 18, 32))
    draw.ellipse((64, H - 132, 78, H - 118), fill=GOLD)
    draw.text((94, H - 138), caption, font=CAPTION, fill=FG)
    draw.text((W - 330, H - 130), "демо · реальные экраны", font=SMALL, fill=MUTED)

    if opacity < 1.0:
        alpha = card.getchannel("A").point(lambda value: int(value * opacity))
        card.putalpha(alpha)
    canvas.paste(card, (dx, dy), card)
    return canvas


def play_poster() -> Image.Image:
    """Постер для видео: реальный экран с крупной кнопкой Play, а не пустой плеер."""
    frame = scene_frame(SCENES[0][0], SCENES[0][1], 1.0)
    draw = ImageDraw.Draw(frame)
    cx, cy = W // 2, H // 2
    draw.ellipse((cx - 44, cy - 44, cx + 44, cy + 44), fill=GOLD)
    draw.polygon([(cx - 13, cy - 22), (cx - 13, cy + 22), (cx + 24, cy)], fill=BG)
    return frame


def frames():
    intro = title_frame("Письмо с заявкой превращается в КП и счёт в 1С")
    for _ in range(70):
        yield intro

    for index, (path, caption) in enumerate(SCENES):
        next_path, next_caption = SCENES[(index + 1) % len(SCENES)]
        last = None
        for step in range(SCENE_FRAMES):
            zoom = 1.0 + 0.045 * (step / (SCENE_FRAMES - 1))
            # Сцена влетает слева снизу: первые ~1,4 с карточка едет в кадр
            # и проявляется. Так переходы читаются как движение, а не как
            # резкая смена статичных слайдов.
            if step < ENTRY_FRAMES:
                t = step / ENTRY_FRAMES
                ease = 1 - (1 - t) ** 3
                dx = int(-130 * (1 - ease))
                dy = int(95 * (1 - ease))
                opacity = min(1.0, 0.25 + 0.75 * t)
            else:
                dx = dy = 0
                opacity = 1.0
            last = scene_frame(path, caption, zoom, dx=dx, dy=dy, opacity=opacity)
            yield last
        nxt = scene_frame(next_path, next_caption, 1.0)
        for step in range(1, FADE_FRAMES + 1):
            yield Image.blend(last, nxt, step / (FADE_FRAMES + 1))

    outro = title_frame("Показать демо: +7 988 868-66-17 · krzkrz@rambler.ru")
    for _ in range(110):
        yield outro


def main() -> int:
    ffmpeg = os.environ.get("FFMPEG_PATH") or shutil.which("ffmpeg")
    if not ffmpeg:
        print("ffmpeg не найден: добавьте в PATH или задайте FFMPEG_PATH")
        return 2
    out = ASSETS / "overview.mp4"
    poster = ASSETS / "overview-poster.jpg"
    cmd = [
        ffmpeg, "-y", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "24", "-preset", "medium",
        "-movflags", "+faststart", str(out),
    ]
    process = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    play_poster().save(poster, quality=86)
    count = 0
    for frame in frames():
        process.stdin.write(frame.tobytes())
        count += 1
    process.stdin.close()
    code = process.wait()
    print("кадров:", count, "секунд:", round(count / FPS, 1), "код:", code)
    print("mp4:", out.stat().st_size // 1024, "КБ")
    return code


if __name__ == "__main__":
    sys.exit(main())
