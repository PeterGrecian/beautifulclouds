"""Shared PIL date+HH:MM burn-in for cloudcam frames.

Used by both `skycam_processor.py` (live hourly encode) and
`rerender_cloudcam_day.py` (night YouTube rerender). One source of truth for
font, layout, and timestamp formatting.
"""

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

DISPLAY_TZ = ZoneInfo("Europe/London")


def epoch_from_stem(stem: str) -> float:
    """Extract capture epoch (seconds, possibly sub-second) from frame stem.

    Frames captured before 2026-05 used integer seconds: '{epoch_s}_day.jpg'
    (10-digit prefix). Newer frames use milliseconds: '{epoch_ms}_day.jpg'
    (13-digit prefix). Magnitude > 2e9 → milliseconds since epoch."""
    n = int(stem.split("_")[0])
    return n / 1000.0 if n >= 2_000_000_000 else float(n)


def burn_frames(frames: list[Path], out_dir: Path, video_w: int = 1280,
                time_only: bool = False) -> list[Path]:
    """Copy each frame to out_dir with timestamp burnt in (London local time).

    By default writes date (bottom-left) and HH:MM (bottom-right). With
    time_only=True writes just HH:MM, bottom-right — the convention chosen
    for starcam since the deliverable is a single-day video and the date
    is in the page surrounding the player.

    HH:MM updates per-frame at minute boundaries."""
    from PIL import Image, ImageDraw, ImageFont

    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 28)
    except OSError:
        font = ImageFont.load_default()

    inset_x_right = int(video_w * 0.05)
    inset_x_left  = int(video_w * 0.02)
    inset_y = 72
    shadow_offset = 2

    def draw_with_shadow(draw, xy, text, anchor):
        x, y = xy
        for dx in range(-shadow_offset, shadow_offset + 1, shadow_offset):
            for dy in range(-shadow_offset, shadow_offset + 1, shadow_offset):
                if dx or dy:
                    draw.text((x + dx, y + dy), text, font=font, fill="black", anchor=anchor)
        draw.text(xy, text, font=font, fill="white", anchor=anchor)

    out_paths = []
    for src in frames:
        epoch = epoch_from_stem(src.stem)
        dt = datetime.fromtimestamp(epoch, tz=DISPLAY_TZ)
        date_text = dt.strftime("%d %b %Y")
        time_text = dt.strftime("%H:%M")

        img = Image.open(src).convert("RGB")
        draw = ImageDraw.Draw(img)
        w, h = img.size
        if not time_only:
            draw_with_shadow(draw, (inset_x_left, h - inset_y), date_text, anchor="lb")
        draw_with_shadow(draw, (w - inset_x_right, h - inset_y), time_text, anchor="rb")

        dst = out_dir / src.name
        img.save(dst, "JPEG", quality=85)
        out_paths.append(dst)
    return out_paths
