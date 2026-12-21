#!/usr/bin/env python3
"""Generate VidGrab launcher icons (adaptive foregrounds + legacy mipmaps).

Usage (from the android/ directory):
    python tools/generate_icons.py

Requires Pillow. All icons are supersampled 4x and downscaled with Lanczos so
edges stay crisp on every screen density.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
RES = ROOT / "app" / "src" / "main" / "res"

DENSITIES = {
    "mdpi": 1.0,
    "hdpi": 1.5,
    "xhdpi": 2.0,
    "xxhdpi": 3.0,
    "xxxhdpi": 4.0,
}

# Gradient stops for the brand background (violet -> fuchsia -> pink).
STOPS = [
    (0.00, (91, 46, 232)),
    (0.52, (168, 62, 240)),
    (1.00, (250, 74, 138)),
]


def lerp_color(t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    for i in range(len(STOPS) - 1):
        t0, c0 = STOPS[i]
        t1, c1 = STOPS[i + 1]
        if t0 <= t <= t1:
            local = (t - t0) / (t1 - t0) if t1 > t0 else 0.0
            return tuple(int(round(c0[k] + (c1[k] - c0[k]) * local)) for k in range(3))
    return STOPS[-1][1]


def gradient_image(size: int) -> Image.Image:
    """Diagonal brand gradient with a soft highlight in the top-left."""
    img = Image.new("RGB", (size, size))
    px = img.load()
    denom = float(size * 2 - 2)
    for y in range(size):
        for x in range(size):
            t = (x + y) / denom
            r, g, b = lerp_color(t)
            # Soft radial highlight near the top-left.
            dx = (x / size - 0.24) / 0.62
            dy = (y / size - 0.2) / 0.62
            glow = max(0.0, 1.0 - (dx * dx + dy * dy)) ** 2 * 0.22
            r = int(r + (255 - r) * glow)
            g = int(g + (255 - g) * glow)
            b = int(b + (255 - b) * glow)
            px[x, y] = (r, g, b)
    return img


def sparkle(draw: ImageDraw.ImageDraw, cx: float, cy: float, radius: float, fill) -> None:
    points = []
    for i in range(8):
        import math

        angle = -math.pi / 2 + i * math.pi / 4
        r = radius if i % 2 == 0 else radius * 0.26
        points.append((cx + r * math.cos(angle), cy + r * math.sin(angle)))
    draw.polygon(points, fill=fill)


def draw_glyph(size: int, color=(255, 255, 255, 255), accent=(255, 214, 236, 255), shadow: bool = True) -> Image.Image:
    """Draw the download glyph on a transparent canvas of `size` pixels.

    Coordinates are normalized so the glyph sits inside the adaptive-icon
    safe zone (roughly x: 0.28-0.74, y: 0.26-0.74).
    """
    s = size
    layer = Image.new("RGBA", (s, s), (0, 0, 0, 0))

    def P(x: float, y: float) -> tuple[float, float]:
        return (x * s, y * s)

    def paint(d: ImageDraw.ImageDraw, dx: float = 0.0, dy: float = 0.0, col=color) -> None:
        stroke = int(round(0.082 * s))
        cap_r = stroke / 2.0

        def line(points, width=stroke, fill=col):
            shifted = [(x * s + dx, y * s + dy) for x, y in points]
            d.line(shifted, fill=fill, width=width, joint="curve")
            for px, py in shifted:
                d.ellipse(
                    [px - width / 2.0, py - width / 2.0, px + width / 2.0, py + width / 2.0],
                    fill=fill,
                )

        # Tray (open-top rounded "U").
        line([(0.315, 0.605), (0.315, 0.655)])
        line([(0.315, 0.655), (0.365, 0.725)])
        line([(0.365, 0.725), (0.635, 0.725)])
        line([(0.635, 0.725), (0.685, 0.655)])
        line([(0.685, 0.655), (0.685, 0.605)])

        # Arrow shaft.
        line([(0.5, 0.265), (0.5, 0.565)])
        # Arrow head.
        line([(0.33, 0.43), (0.5, 0.60)])
        line([(0.67, 0.43), (0.5, 0.60)])

        # Sparkles.
        sparkle(d, 0.705 * s + dx, 0.285 * s + dy, 0.058 * s, accent)
        sparkle(d, 0.30 * s + dx, 0.36 * s + dy, 0.032 * s, accent)

    if shadow:
        sh = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        sd = ImageDraw.Draw(sh)
        paint(sd, dx=0.0, dy=0.014 * s, col=(26, 8, 56, 110))
        sh = sh.filter(ImageFilter.GaussianBlur(radius=max(1.0, 0.012 * s)))
        layer = Image.alpha_composite(layer, sh)

    d = ImageDraw.Draw(layer)
    paint(d)
    return layer


def fit_glyph(size: int, scale: float) -> Image.Image:
    """Glyph layer scaled up around the center for legacy (non-adaptive) icons."""
    if scale <= 1.0:
        return draw_glyph(size)
    big = int(round(size * scale))
    glyph = draw_glyph(big)
    offset = (big - size) // 2
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas.paste(glyph, (-offset, -offset), glyph)
    return canvas


def downscale(img: Image.Image, target: int) -> Image.Image:
    return img.resize((target, target), Image.LANCZOS)


def rounded_mask(size: int, radius_ratio: float) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    d = ImageDraw.Draw(mask)
    r = int(round(size * radius_ratio))
    d.rounded_rectangle([0, 0, size - 1, size - 1], radius=r, fill=255)
    return mask


def circle_mask(size: int) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    d = ImageDraw.Draw(mask)
    d.ellipse([0, 0, size - 1, size - 1], fill=255)
    return mask


def main() -> None:
    for name, factor in DENSITIES.items():
        folder = RES / f"mipmap-{name}"
        folder.mkdir(parents=True, exist_ok=True)

        # --- Adaptive icon foreground (108dp canvas) ------------------------
        fg_target = int(round(108 * factor))
        ss = 4
        fg_size = fg_target * ss
        fg = draw_glyph(fg_size)
        downscale(fg, fg_target).save(folder / "ic_launcher_foreground.png", optimize=True)

        # Monochrome layer for themed icons (Android 13+).
        mono_size = fg_target * ss
        mono = Image.new("RGBA", (mono_size, mono_size), (0, 0, 0, 0))
        md = ImageDraw.Draw(mono)
        glyph_mono = draw_glyph(mono_size, color=(255, 255, 255, 255), accent=(255, 255, 255, 255), shadow=False)
        mono = Image.alpha_composite(mono, glyph_mono)
        downscale(mono, fg_target).save(folder / "ic_launcher_monochrome.png", optimize=True)

        # --- Legacy square + round icons (48dp) -----------------------------
        legacy_target = int(round(48 * factor))
        L = legacy_target * ss
        bg = gradient_image(L).convert("RGBA")
        glyph = fit_glyph(L, 1.52)

        square = Image.alpha_composite(bg, glyph)
        square.putalpha(rounded_mask(L, 0.225))
        downscale(square, legacy_target).save(folder / "ic_launcher.png", optimize=True)

        round_img = Image.alpha_composite(bg, glyph)
        round_img.putalpha(circle_mask(L))
        downscale(round_img, legacy_target).save(folder / "ic_launcher_round.png", optimize=True)

    # Splash / Play icon: 512px transparent-background rounded icon in drawables.
    L = 512 * 2
    bg = gradient_image(L).convert("RGBA")
    splash = Image.alpha_composite(bg, fit_glyph(L, 1.52))
    splash.putalpha(rounded_mask(L, 0.225))
    drawable = RES / "drawable"
    drawable.mkdir(parents=True, exist_ok=True)
    downscale(splash, 512).save(drawable / "ic_splash_logo.png", optimize=True)

    print("Icons generated under", RES)


if __name__ == "__main__":
    main()
