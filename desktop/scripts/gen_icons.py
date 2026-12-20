#!/usr/bin/env python3
"""Generate Avalon Desktop icons locally without committing build products.

Use the application PNG when available, with a neutral handoff fallback.
  - 32x32.png
  - 128x128.png
  - 128x128@2x.png (256x256)
  - icon.png (512x512)
  - icon.ico (multi-resolution Windows ICO)
  - icon.icns (macOS ICNS container with Big Sur safe margins, ic10 1024px, and Retina chunks)
  - tray-template.png (44x44 monochrome pure-black transparent macOS menu bar template icon)
"""
from __future__ import annotations

import argparse
from io import BytesIO
import os
from pathlib import Path
import struct

try:
    from PIL import Image, ImageDraw
except ImportError as exc:
    raise SystemExit(
        "Pillow is required to generate desktop icons. Install it with: python3 -m pip install Pillow"
    ) from exc

DESKTOP_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = DESKTOP_DIR.parent
DEFAULT_OUT_DIR = DESKTOP_DIR / "src-tauri" / "icons"
BRAND_PNG = REPO_ROOT / "assets" / "brand" / "avalon" / "identity" / "logo" / "avalon.png"


def _handoff_symbol(draw: ImageDraw.ImageDraw, size: int, *, template: bool) -> None:
    scale = size / 64
    for x, y, hue in [(46, 23, "#68d7cb"), (18, 41, "#edf6ff")]:
        color = "#000000" if template else hue
        draw.rounded_rectangle(tuple(int(a * scale) for a in (15, y - 3, 49, y + 3)),
                               radius=int(3 * scale), fill=color)
        draw.ellipse(tuple(int(a * scale) for a in (x - 7, y - 7, x + 7, y + 7)), fill=color)


def _application_png() -> Image.Image | None:
    """Read only the application mark. Local or unbranded builds may omit it."""
    if os.environ.get("AVALON_FOSS_BRAND", "").strip().lower() in {"1", "true", "yes", "on"}:
        return None
    try:
        if (
            not BRAND_PNG.is_file()
            or BRAND_PNG.resolve() != BRAND_PNG.absolute()
            or BRAND_PNG.stat().st_size > 8 * 1024 * 1024
        ):
            return None
        with Image.open(BRAND_PNG, formats=["PNG"]) as source:
            if source.size != (1024, 1024) or source.mode not in ("RGB", "RGBA") or source.is_animated:
                return None
            image = source.convert("RGBA")
            image.info.clear()
            return image
    except (OSError, RuntimeError, ValueError, Image.DecompressionBombError):
        return None


def render_avalon_master(master_size: int = 1024) -> Image.Image:
    logo = _application_png()
    if logo is not None:
        if logo.size == (master_size, master_size):
            return logo
        return logo.resize((master_size, master_size), Image.Resampling.LANCZOS)
    image = Image.new("RGBA", (master_size, master_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, master_size - 1, master_size - 1),
                           radius=round(master_size * 15 / 64), fill="#17283c")
    _handoff_symbol(draw, master_size, template=False)
    return image


def render_macos_icns_master(
    master: Image.Image,
    canvas_size: int = 1024,
    margin_ratio: float = 0.09765625,
) -> Image.Image:
    """Apply standard macOS Big Sur+ ~10% safe padding around the rounded-square emblem."""
    margin_px = int(round(canvas_size * margin_ratio))
    inner_size = max(1, canvas_size - 2 * margin_px)
    scaled = master.resize((inner_size, inner_size), Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    canvas.paste(scaled, (margin_px, margin_px), scaled)
    return canvas


def render_macos_tray_template(size: int = 44) -> Image.Image:
    image = Image.new("RGBA", (4 * size, 4 * size), (0, 0, 0, 0))
    _handoff_symbol(ImageDraw.Draw(image), 4 * size, template=True)
    return image.resize((size, size), Image.Resampling.LANCZOS)


def _encode_png(image: Image.Image, size: int) -> bytes:
    resized = image.resize((size, size), Image.Resampling.LANCZOS)
    buf = BytesIO()
    resized.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


ICNS_CHUNKS: tuple[tuple[bytes, int], ...] = (
    (b"icp4", 16),    # 16x16 @1x
    (b"ic11", 32),    # 16x16 @2x (Retina)
    (b"icp5", 32),    # 32x32 @1x
    (b"ic12", 64),    # 32x32 @2x (Retina)
    (b"icp6", 64),    # 64x64 @1x
    (b"ic07", 128),   # 128x128 @1x
    (b"ic13", 256),   # 128x128 @2x (Retina)
    (b"ic08", 256),   # 256x256 @1x
    (b"ic14", 512),   # 256x256 @2x (Retina)
    (b"ic09", 512),   # 512x512 @1x
    (b"ic10", 1024),  # 512x512 @2x (Retina / 1024px)
)


def _write_icns(master: Image.Image, target: Path) -> None:
    """Write a complete macOS .icns container with Big Sur safe margins, ic10, and Retina chunks."""
    macos_master = render_macos_icns_master(master, canvas_size=1024)
    chunks = bytearray()
    for tag, px in ICNS_CHUNKS:
        png_bytes = _encode_png(macos_master, px)
        chunks.extend(tag)
        chunks.extend(struct.pack(">I", 8 + len(png_bytes)))
        chunks.extend(png_bytes)

    total_len = 8 + len(chunks)
    with target.open("wb") as fp:
        fp.write(b"icns")
        fp.write(struct.pack(">I", total_len))
        fp.write(chunks)


def generate_icons(out_dir: Path = DEFAULT_OUT_DIR) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    master = render_avalon_master(1024)

    outputs: list[Path] = []
    png_specs = [
        ("32x32.png", 32),
        ("128x128.png", 128),
        ("128x128@2x.png", 256),
        ("icon.png", 512),
    ]
    for filename, px in png_specs:
        dest = out_dir / filename
        resized = master.resize((px, px), Image.Resampling.LANCZOS)
        resized.save(dest, format="PNG", optimize=True)
        outputs.append(dest)

    tray_template_path = out_dir / "tray-template.png"
    tray_template = render_macos_tray_template(44)
    tray_template.save(tray_template_path, format="PNG", optimize=True)
    outputs.append(tray_template_path)

    ico_path = out_dir / "icon.ico"
    ico_master = master.resize((256, 256), Image.Resampling.LANCZOS)
    ico_master.save(
        ico_path,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    outputs.append(ico_path)

    icns_path = out_dir / "icon.icns"
    _write_icns(master, icns_path)
    outputs.append(icns_path)

    return outputs


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate Avalon Desktop icons locally at build time.")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Destination directory for generated icons (default: desktop/src-tauri/icons)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    generated = generate_icons(args.out_dir)
    print(f"Generated {len(generated)} Avalon desktop icon files in {args.out_dir}:")
    for path in generated:
        print(f"  - {path.name} ({path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
