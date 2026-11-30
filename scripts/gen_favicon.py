"""Generate the workbench favicon set from a single geometry definition.

Run: uv run python scripts/gen_favicon.py

Outputs (all under stocktalk/platform/static/):
  favicon.svg            vector, preferred by modern browsers
  favicon-16.png         16px tab icon
  favicon-32.png         32px tab icon / desktop shortcut
  favicon-192.png        Android / PWA
  apple-touch-icon.png   180px iOS home screen
  favicon.ico            16/32/48 multi-size fallback for legacy WebKit
and evidence/favicon-preview.png for visual review.

Design: deep ink-green rounded tile (matches the topbar gradient), a white
speech bubble (the debate), a rising red trend line inside it (红涨), and a
small gold bubble (the opposing view). No text, so it stays legible at 16px.
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "stocktalk" / "platform" / "static"
EVIDENCE = ROOT / "evidence"

# --- one geometry, in a 64x64 viewBox -------------------------------------
VIEW = 64.0
S = 8                       # supersample factor for crisp downscaling
W = H = int(VIEW * S)

INK_TOP = (16, 46, 43)      # #102e2b
INK_BOTTOM = (27, 74, 63)   # #1b4a3f
OUTLINE = "#09221e"
PAPER = "#ffffff"
UP = "#e0574a"              # 涨 = 红
GOLD = "#f2c66d"
GOLD_INK = "#183a30"

CARD = (2, 2, 62, 62)
CARD_R = 15
BUBBLE = (12, 15, 50, 41)
BUBBLE_R = 8.5
TAIL = [(19, 41), (19, 49.5), (28.5, 41)]
TREND = [(19, 33), (26, 28.5), (32, 31), (43, 22.5)]
TREND_W = 4
END_R = 3.4
MINI = (36, 36, 54, 50)
MINI_R = 6
MINI_TAIL = [(47, 50), (47, 55), (52, 50)]
DOTS = [(42.5, 43), (48.5, 43)]
DOT_R = 1.9


def px(v: float) -> int:
    return int(round(v * S))


def rgba(hex_color: str) -> tuple[int, int, int, int]:
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 255)


def gradient() -> Image.Image:
    """Diagonal ink-green gradient, same direction as the topbar."""
    pixels = []
    for y in range(H):
        fy = y / (H - 1)
        for x in range(W):
            t = 0.5 * (x / (W - 1)) + 0.5 * fy
            pixels.append(tuple(int(INK_TOP[i] + (INK_BOTTOM[i] - INK_TOP[i]) * t) for i in range(3)))
    image = Image.new("RGB", (W, H))
    image.putdata(pixels)
    return image


def master() -> Image.Image:
    card = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask).rounded_rectangle([px(CARD[0]), px(CARD[1]), px(CARD[2]), px(CARD[3])],
                                          radius=px(CARD_R), fill=255)
    card.paste(gradient(), (0, 0), mask)
    draw = ImageDraw.Draw(card)
    draw.rounded_rectangle([px(CARD[0]), px(CARD[1]), px(CARD[2]), px(CARD[3])],
                           radius=px(CARD_R), outline=rgba(OUTLINE), width=px(1.2))

    # main speech bubble + tail
    draw.rounded_rectangle([px(BUBBLE[0]), px(BUBBLE[1]), px(BUBBLE[2]), px(BUBBLE[3])],
                           radius=px(BUBBLE_R), fill=rgba(PAPER))
    draw.polygon([(px(x), px(y)) for x, y in TAIL], fill=rgba(PAPER))

    # rising trend inside the bubble
    up = rgba(UP)
    line = [(px(x), px(y)) for x, y in TREND]
    draw.line(line, fill=up, width=px(TREND_W), joint="curve")
    for x, y in line:                       # round caps / joints
        r = px(TREND_W) / 2
        draw.ellipse([x - r, y - r, x + r, y + r], fill=up)
    r = px(END_R)
    ex, ey = line[-1]
    draw.ellipse([ex - r, ey - r, ex + r, ey + r], fill=up)

    # the other side of the debate
    draw.rounded_rectangle([px(MINI[0]), px(MINI[1]), px(MINI[2]), px(MINI[3])],
                           radius=px(MINI_R), fill=rgba(GOLD))
    draw.polygon([(px(x), px(y)) for x, y in MINI_TAIL], fill=rgba(GOLD))
    for x, y in DOTS:
        r = px(DOT_R)
        draw.ellipse([px(x) - r, px(y) - r, px(x) + r, px(y) + r], fill=rgba(GOLD_INK))
    return card


def svg() -> str:
    def pts(seq):
        return " ".join(f"{x:g},{y:g}" for x, y in seq)

    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">
  <defs><linearGradient id="ink" x1="0" y1="0" x2="1" y2="1">
    <stop offset="0" stop-color="#102e2b"/><stop offset="1" stop-color="#1b4a3f"/>
  </linearGradient></defs>
  <rect x="{CARD[0]}" y="{CARD[1]}" width="{CARD[2]-CARD[0]}" height="{CARD[3]-CARD[1]}" rx="{CARD_R}" fill="url(#ink)" stroke="{OUTLINE}" stroke-width="1.2"/>
  <rect x="{BUBBLE[0]}" y="{BUBBLE[1]}" width="{BUBBLE[2]-BUBBLE[0]}" height="{BUBBLE[3]-BUBBLE[1]}" rx="{BUBBLE_R}" fill="{PAPER}"/>
  <polygon points="{pts(TAIL)}" fill="{PAPER}"/>
  <polyline points="{pts(TREND)}" fill="none" stroke="{UP}" stroke-width="{TREND_W}" stroke-linecap="round" stroke-linejoin="round"/>
  <circle cx="{TREND[-1][0]:g}" cy="{TREND[-1][1]:g}" r="{END_R}" fill="{UP}"/>
  <rect x="{MINI[0]}" y="{MINI[1]}" width="{MINI[2]-MINI[0]}" height="{MINI[3]-MINI[1]}" rx="{MINI_R}" fill="{GOLD}"/>
  <polygon points="{pts(MINI_TAIL)}" fill="{GOLD}"/>
  <circle cx="{DOTS[0][0]:g}" cy="{DOTS[0][1]:g}" r="{DOT_R}" fill="{GOLD_INK}"/>
  <circle cx="{DOTS[1][0]:g}" cy="{DOTS[1][1]:g}" r="{DOT_R}" fill="{GOLD_INK}"/>
</svg>
'''


def font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    # PingFang is not present on every macOS install; use fonts that actually
    # carry CJK glyphs, otherwise the preview labels render as tofu boxes.
    for path in ("/System/Library/Fonts/Hiragino Sans GB.ttc",
                 "/System/Library/Fonts/STHeiti Medium.ttc",
                 "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
                 "/System/Library/Fonts/Helvetica.ttc"):
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                pass
    return ImageFont.load_default()


def preview(icon: Image.Image) -> Image.Image:
    """Show the icon at 64/32/16 on light and dark tab bars, for visual review."""
    canvas = Image.new("RGB", (900, 500), (244, 247, 243))
    d = ImageDraw.Draw(canvas)
    title = font(24)
    label = font(15)
    small = font(12)
    d.text((36, 24), "谈股论金 · favicon 预览", font=title, fill=(23, 46, 52))

    def row(top: int, dark: bool, name: str) -> None:
        bg = (16, 46, 43) if dark else (255, 255, 255)
        fg = (215, 235, 224) if dark else (105, 128, 124)
        d.rounded_rectangle([(30, top), (870, top + 176)], radius=14, fill=bg,
                            outline=(221, 230, 224) if not dark else bg)
        d.text((52, top + 18), name, font=label, fill=fg)
        for i, size in enumerate((64, 32, 16)):
            x = 70 + i * 170
            y = top + 62 + (64 - size) // 2
            tile = icon.resize((size, size), Image.LANCZOS)
            canvas.paste(tile, (x, y), tile)
            d.text((x + size + 16, top + 78), f"{size}px", font=small, fill=fg)
        d.text((640, top + 74), "深墨绿 · 白气泡 · 红涨线", font=small, fill=fg)

    row(74, False, "浅色标签栏")
    row(272, True, "深色标签栏")
    d.text((36, 468), "favicon.svg / favicon-16.png / favicon-32.png / favicon.ico / apple-touch-icon.png",
           font=small, fill=(105, 128, 124))
    return canvas


def main() -> None:
    STATIC.mkdir(parents=True, exist_ok=True)
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    icon = master()
    (STATIC / "favicon.svg").write_text(svg(), encoding="utf-8")
    for size in (16, 32, 192):
        icon.resize((size, size), Image.LANCZOS).save(STATIC / f"favicon-{size}.png")
    icon.resize((180, 180), Image.LANCZOS).save(STATIC / "apple-touch-icon.png")
    icon.resize((256, 256), Image.LANCZOS).save(
        STATIC / "favicon.ico", format="ICO", sizes=[(16, 16), (32, 32), (48, 48)])
    preview(icon).save(EVIDENCE / "favicon-preview.png")
    for path in sorted(STATIC.glob("favicon*")) + [STATIC / "apple-touch-icon.png"]:
        print(f"{path.relative_to(ROOT)}  {path.stat().st_size:>7} B")


if __name__ == "__main__":
    main()
