"""Generates extension/icons/icon-{16,32,48,128}.png (lit/active) and icon-off-*.png (greyed).

Lossless: drawn at 8x and box-downsampled, saved as RGBA PNG. Needs Pillow:  python3 scripts/make-icons.py
"""
from pathlib import Path
from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parents[1] / "extension" / "icons"
S = 1024  # master size


def master(active: bool) -> Image.Image:
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    bg = (88, 40, 140, 255) if active else (122, 122, 130, 255)
    fg = (255, 255, 255, 255) if active else (225, 225, 230, 255)
    d.rounded_rectangle((0, 0, S - 1, S - 1), radius=int(S * 0.2), fill=bg)
    # play triangle, optically centred
    d.polygon([(S * 0.36, S * 0.2), (S * 0.36, S * 0.8), (S * 0.8, S * 0.5)], fill=fg)
    if active:  # green "lit" dot with a light ring, bottom-right
        r = S * 0.2
        cx, cy = S * 0.78, S * 0.78
        d.ellipse((cx - r - S * 0.04, cy - r - S * 0.04, cx + r + S * 0.04, cy + r + S * 0.04), fill=(255, 255, 255, 255))
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(30, 190, 100, 255))
    return im


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for active, prefix in ((True, "icon"), (False, "icon-off")):
        m = master(active)
        for n in (16, 32, 48, 128):
            m.resize((n, n), Image.BOX).save(OUT / ("%s-%d.png" % (prefix, n)), optimize=True)
    print("wrote", sorted(p.name for p in OUT.iterdir()))


if __name__ == "__main__":
    main()
