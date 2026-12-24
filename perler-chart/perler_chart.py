#!/usr/bin/env python3
"""Turn an image into a perler-bead chart with MARD color codes.

Downsamples the image to a bead grid, quantizes each cell to the nearest
color in a MARD palette subset, and renders a chart PNG where every cell
is labeled with its MARD code, plus coordinates and a legend with bead
counts per color.

Usage:
    python3 perler_chart.py input.png -o chart.png --width 40
    python3 perler_chart.py input.png --width 32 --max-colors 8

Requires Pillow: pip install pillow

The bundled palette is a common subset of the MARD 221 system
(A yellow/orange, B green, C blue, D purple, E pink, F red,
G brown/skin, H black/white/gray, M muted). Extend PALETTE with more
codes from your shop's color card as needed; note that the same code
can differ slightly between brands, so cross-check before buying.
"""
import argparse
import colorsys
from collections import Counter

from PIL import Image, ImageDraw, ImageFont

# MARD code -> (name, (r, g, b))
PALETTE = {
    "H7": ("black", (0, 0, 0)),
    "H2": ("white", (255, 255, 255)),
    "H3": ("light gray", (200, 200, 200)),
    "H5": ("dark gray", (90, 90, 90)),
    "F17": ("light skin", (255, 219, 185)),
    "G19": ("medium skin", (232, 176, 138)),
    "G8": ("dark brown", (120, 72, 40)),
    "G2": ("brown", (160, 100, 60)),
    "A26": ("golden yellow", (250, 200, 40)),
    "A4": ("yellow", (255, 235, 90)),
    "A11": ("orange", (245, 140, 40)),
    "F5": ("red", (220, 40, 40)),
    "F2": ("dark red", (160, 20, 30)),
    "E5": ("pink", (250, 160, 190)),
    "E2": ("light pink", (255, 205, 225)),
    "D14": ("purple", (110, 60, 160)),
    "D6": ("light purple", (180, 150, 220)),
    "C5": ("blue", (40, 90, 200)),
    "C2": ("light blue", (140, 200, 240)),
    "C9": ("dark blue", (25, 40, 110)),
    "B5": ("green", (50, 170, 80)),
    "B2": ("light green", (150, 220, 150)),
    "B9": ("dark green", (20, 100, 50)),
    "M3": ("muted beige", (210, 190, 160)),
}


def nearest_code(rgb, palette):
    """Nearest palette color by weighted RGB distance (human-eye-ish)."""
    r, g, b = rgb
    best, best_d = None, None
    for code, (_, (pr, pg, pb)) in palette.items():
        d = 0.30 * (r - pr) ** 2 + 0.59 * (g - pg) ** 2 + 0.11 * (b - pb) ** 2
        if best_d is None or d < best_d:
            best, best_d = code, d
    return best


def limit_palette(cells, palette, max_colors):
    """Keep only the max_colors most-used codes, remap the rest."""
    counts = Counter(cells)
    if len(counts) <= max_colors:
        return cells
    keep = {code for code, _ in counts.most_common(max_colors)}
    sub = {c: palette[c] for c in keep}
    return [c if c in keep else nearest_code(palette[c][1], sub) for c in cells]


def clean_isolated(grid, w, h):
    """Replace single stray cells with the majority of their neighbors."""
    out = list(grid)
    for y in range(h):
        for x in range(w):
            i = y * w + x
            neigh = []
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, ny = x + dx, y + dy
                if 0 <= nx < w and 0 <= ny < h:
                    neigh.append(grid[ny * w + nx])
            if neigh and grid[i] not in neigh:
                out[i] = Counter(neigh).most_common(1)[0][0]
    return out


def render(grid, w, h, palette, cell=28):
    counts = Counter(grid)
    legend_h = 30 + 22 * ((len(counts) + 3) // 4)
    img = Image.new("RGB", (w * cell + 40, h * cell + 40 + legend_h), "white")
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.load_default(size=11)
        small = ImageFont.load_default(size=9)
    except TypeError:  # older Pillow
        font = small = ImageFont.load_default()
    for x in range(w):
        d.text((40 + x * cell + cell // 2 - 4, 12), str(x + 1), fill="black", font=small)
    for y in range(h):
        d.text((14, 40 + y * cell + cell // 2 - 5), str(y + 1), fill="black", font=small)
    for y in range(h):
        for x in range(w):
            code = grid[y * w + x]
            rgb = palette[code][1]
            x0, y0 = 40 + x * cell, 40 + y * cell
            d.rectangle([x0, y0, x0 + cell - 1, y0 + cell - 1], fill=rgb,
                        outline=(180, 180, 180))
            lum = 0.30 * rgb[0] + 0.59 * rgb[1] + 0.11 * rgb[2]
            d.text((x0 + 3, y0 + cell // 2 - 6), code,
                   fill="black" if lum > 140 else "white", font=small)
    for gx in range(0, w + 1, 10):  # red guide lines every 10 cells
        d.line([(40 + gx * cell, 40), (40 + gx * cell, 40 + h * cell)], fill=(230, 60, 60))
    for gy in range(0, h + 1, 10):
        d.line([(40, 40 + gy * cell), (40 + w * cell, 40 + gy * cell)], fill=(230, 60, 60))
    ly = 40 + h * cell + 12
    d.text((40, ly), f"{w}x{h}, {len(counts)} colors, {sum(counts.values())} beads",
           fill="black", font=font)
    for i, (code, n) in enumerate(counts.most_common()):
        name, rgb = palette[code]
        lx = 40 + (i % 4) * (w * cell // 4)
        yy = ly + 24 + (i // 4) * 22
        d.rectangle([lx, yy, lx + 14, yy + 14], fill=rgb, outline=(150, 150, 150))
        d.text((lx + 18, yy + 1), f"{code} {name} x{n}", fill="black", font=font)
    return img


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("input")
    ap.add_argument("-o", "--output", default="chart.png")
    ap.add_argument("--width", type=int, default=40, help="grid width in beads")
    ap.add_argument("--max-colors", type=int, default=12)
    ap.add_argument("--no-clean", action="store_true", help="keep isolated cells")
    args = ap.parse_args()

    img = Image.open(args.input).convert("RGB")
    w = args.width
    h = max(1, round(img.height * w / img.width))
    small = img.resize((w, h), Image.LANCZOS)
    cells = [nearest_code(px, PALETTE) for px in small.getdata()]
    cells = limit_palette(cells, PALETTE, args.max_colors)
    if not args.no_clean:
        cells = clean_isolated(cells, w, h)
    chart = render(cells, w, h, PALETTE)
    chart.save(args.output)
    counts = Counter(cells)
    print(f"{args.output}: {w}x{h}, {len(counts)} colors, {sum(counts.values())} beads")
    for code, n in counts.most_common():
        print(f"  {code} {PALETTE[code][0]} x{n}")


if __name__ == "__main__":
    main()
