"""Generates assets/icon.png, icon.ico and icon.icns (requires Pillow).

    python tools/make_icons.py
"""
from pathlib import Path

from PIL import Image, ImageDraw

ASSETS = Path(__file__).resolve().parent.parent / "assets"
S = 1024


def draw():
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # Rounded-square background
    d.rounded_rectangle((40, 40, S - 40, S - 40), radius=200, fill="#1565C0")
    # SD card body with the clipped top-right corner
    l, t, r, b, cut = 270, 170, 754, 780, 130
    d.polygon([(l, t), (r - cut, t), (r, t + cut), (r, b), (l, b)], fill="white")
    # Contacts
    for i in range(4):
        x = l + 50 + i * 85
        d.rounded_rectangle((x, t + 40, x + 50, t + 170), radius=12, fill="#1565C0")
    # Down arrow (offload)
    cx, top = S // 2, 420
    d.rectangle((cx - 45, top, cx + 45, top + 200), fill="#FF8F00")
    d.polygon([(cx - 130, top + 190), (cx + 130, top + 190), (cx, top + 330)], fill="#FF8F00")
    return img


def main():
    ASSETS.mkdir(exist_ok=True)
    img = draw()
    img.resize((256, 256), Image.LANCZOS).save(ASSETS / "icon.png")
    img.save(ASSETS / "icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    img.save(ASSETS / "icon.icns")
    print("Icons written to", ASSETS)


if __name__ == "__main__":
    main()
