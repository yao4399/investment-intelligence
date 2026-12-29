#!/usr/bin/env python3
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageOps


ROOT = Path(__file__).resolve().parent
MASTER = ROOT / "assets" / "AppIcon-cozy-master.png"
ICONSET = ROOT / "WeiboArchive.iconset"
ICONSET.mkdir(exist_ok=True)


def prepare_modern_icon(image: Image.Image) -> Image.Image:
    """Normalize the generated cozy artwork and give it clean macOS corners."""

    master = ImageOps.fit(
        image.convert("RGB"),
        (1024, 1024),
        method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.5),
    )
    alpha = Image.new("L", master.size, 0)
    draw = ImageDraw.Draw(alpha)
    # Keep generous transparent breathing room around the soft rounded tile.
    draw.rounded_rectangle((38, 38, 986, 986), radius=220, fill=255)
    alpha = alpha.filter(ImageFilter.GaussianBlur(0.8))
    result = master.convert("RGBA")
    result.putalpha(alpha)
    return result


def save_iconset() -> None:
    master = prepare_modern_icon(Image.open(MASTER))
    entries = [
        ("icon_16x16.png", 16),
        ("icon_16x16@2x.png", 32),
        ("icon_32x32.png", 32),
        ("icon_32x32@2x.png", 64),
        ("icon_128x128.png", 128),
        ("icon_128x128@2x.png", 256),
        ("icon_256x256.png", 256),
        ("icon_256x256@2x.png", 512),
        ("icon_512x512.png", 512),
        ("icon_512x512@2x.png", 1024),
    ]
    for name, size in entries:
        resized = master.resize((size, size), Image.Resampling.LANCZOS)
        resized.save(ICONSET / name, optimize=True)


if __name__ == "__main__":
    save_iconset()
