#!/usr/bin/env python3
"""Deterministic local 2.5D artwork decomposer & atlas builder for Avalon Saber Starlight Rig.

Builds:
  1. assets/brand/avalon/characters/saber/saber-knight-rig-atlas.webp
     (Body base with harmonic Clean Face + 5-layer facial stack + ahoge + ribbon tails)
  2. assets/brand/avalon/characters/saber/saber-knight-poses-atlas.webp
     (4 transparent pose sprites: wave, read, sword, sleep)
  3. assets/brand/avalon/characters/saber/saber-knight-actions-atlas.webp
     (4 transparent extra action sprites with translucent magic VFX unmixing: leap, command, note, guard)
  4. assets/brand/avalon/characters/saber/saber-penguin-rig-atlas.webp
     (Wingless penguin body + left/right articulated wings + blink/smile eyes + blush)
  5. assets/brand/avalon/characters/saber/saber-penguin-companion.webp
     (Clean transparent standalone star-crown penguin companion icon)
  6. assets/brand/avalon/mascot/saber-mascot-knight{,-blink,-happy,-thinking}.webp
     (2D master-art peeking portraits composed directly from the 5-layer facial stack)
  7. assets/brand/avalon/mascot/saber-mascot-paws.webp
     (2D master-art knight fingerless gloves precisely aligned to composer rim y=311)
  8. web/rig/saber-knight-rig.json
     (Open-semantic UTF-8 rig specification with sprite rects, poses, anchors, facial stack & physics)

Optional outputs (outside repo):
  --export-layers <dir>  Export every decomposed layer as standalone transparent PNGs.
  --audit-dir <dir>      Export 5 high-resolution 200% dual-background inspection sheets.

Master Artwork & Tier A/B Licensing Boundary:
  - Rebuilding the WebP atlases from scratch requires external master PNG sheets passed via
    `--masters-dir`. Those raw high-resolution master PNGs are private studio artworks owned by
    © Avalon Project and are intentionally excluded from the public Git repository.
  - This build script (`scripts/build_saber_25d_assets.py`) and the open-semantic rig spec
    (`web/rig/saber-knight-rig.json`) belong to Tier A source code (GNU AGPL-3.0, decoupled under
    AGPL-3.0 §5 Aggregate and automatically bypassed when `AVALON_BRAND_ASSETS=minimal`).
  - Generated 2.5D WebP atlases and 2D peeking portraits under
    `assets/brand/avalon/{characters/saber,mascot}/` belong to Tier B artwork and are distributed
    under `CC BY-NC-SA 4.0 + Avalon Community Guidelines (see assets/brand/avalon/ASSETS_LICENSE.md)`.
"""
from __future__ import annotations

import argparse
from collections import deque
import hashlib
from io import BytesIO
import json
import math
from pathlib import Path
import sys
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LICENSE = (
    "CC BY-NC-SA 4.0 + Avalon Community Guidelines "
    "(see assets/brand/avalon/ASSETS_LICENSE.md)"
)

MAX_CHAR_WEBP_BYTES = 600 * 1024
MAX_MASCOT_WEBP_BYTES = 120 * 1024

# Known enclosed pure-white background gaps trapped by floating hair strands / ribbons.
# All interior garment / highlight / sclera whites are strictly preserved.
FRONT_EXTRA_BG_SEEDS: tuple[tuple[int, int], ...] = (
    (318, 280),  # Left upper floating strand loop
    (300, 372),  # Left lower floating strand loop
    (698, 430),  # Narrow gap between right hair tips and dark ribbon
    (301, 424),  # Tiny left lower hair tip gap
)

POSES_EXTRA_BG_SEEDS: tuple[tuple[int, int], ...] = (
    (284, 108),  # Wave: upper-left strand loop
    (480, 149),  # Wave: hair-to-ribbon gap
    (783, 182),  # Read: left strand loop
    (790, 222),  # Read: book corner to left hair gap
    (285, 545),  # Sword: left strand loop below hair
    (298, 508),  # Sword: left strand loop near sword
    (476, 526),  # Sword: narrow gap between right ribbon tails
    (719, 678),  # Sleep: left strand loop
    (948, 639),  # Sleep: right hair-to-ribbon gap
)

# Verified enclosed pure-white background gaps in saber_actions_4grid_master.png (1248x832).
# All interior pure-white dress/sleeves/hair highlights, note quill feathers, and sclera are strictly preserved.
ACTIONS_EXTRA_BG_SEEDS: tuple[tuple[int, int], ...] = (
    # Leap (upper-left)
    (274, 149),  # Left floating hair curl loop
    (464, 173),  # Right hair to navy ribbon gap
    (480, 152),  # Triangle gap between navy bow fold and trailing ribbon
    # Command (upper-right)
    (793, 138),  # Left floating hair loop
    (790, 155),  # Left lower hair strand gap
    (789, 182),  # Left lower hair-to-cheek strand gap
    (964, 149),  # Enclosed gap between bow fold and left ribbon tail
    (967, 170),  # Right hair to ribbon fork gap
    # Note (lower-left) — note: (292, 562) is interior white feather vane and MUST NOT be seeded!
    (341, 459),  # Large enclosed ahoge oval loop
    (301, 543),  # Feather quill to left hair upper triangle gap
    (479, 565),  # Right hair to ribbon gap
    (484, 527),  # Right navy ribbon upper fork gap
    (490, 546),  # Right navy ribbon lower fork gap
    # Guard (lower-right)
    (787, 551),  # Left floating hair loop above shield
    (751, 574),  # Upper shield apex to ice-blue ring void
    (745, 603),  # Shield upper-left quadrant void
    (756, 593),  # Upper-left star arm micro-void
    (726, 623),  # Left star arm upper intersection micro-void
    (734, 646),  # Shield lower-left upper quadrant void
    (749, 669),  # Shield lower-left lower quadrant void
    (755, 680),  # Lower-left star base micro-void
    (775, 591),  # Shield upper-right inner void
    (797, 606),  # Shield upper-right outer void between fingers & upper-right diamond
    (786, 650),  # Lower-right micro-void beneath wrist cuff
    (778, 666),  # Shield lower-right inner void
    (792, 662),  # Shield lower-right outer void between cuff & cape
)

# Verified enclosed pure-white gaps strictly between floating left hair strands & right finger gap in
# saber_knight_peeking_ledge_master.png (1152x864). Interior white shoulders/sleeves are NEVER seeded.
PEEKING_LEDGE_EXTRA_BG_SEEDS: tuple[tuple[int, int], ...] = (
    (396, 260),  # Left upper floating hair loop
    (362, 384),  # Left lower floating hair loop
    (632, 687),  # Right hand enclosed white gap between ring & pinky fingers
)

# Canonical 1024x1024 head clip polygon retaining full head + chin + neck stub + full left/right
# silver hair tips while cleanly removing the standing front master's collar, star brooch & shoulders.
PEEKING_HEAD_CLIP_POLY_CANON: tuple[tuple[int, int], ...] = (
    (0, 0),
    (1024, 0),
    (1024, 540),
    (718, 540),
    (710, 476),
    (620, 478),
    (578, 470),
    (566, 462),
    (566, 445),
    (542, 444),
    (539, 456),
    (516, 458),
    (494, 456),
    (492, 446),
    (464, 448),
    (464, 465),
    (446, 472),
    (402, 488),
    (340, 488),
    (250, 470),
    (0, 470),
)


# ---------------------------------------------------------------------------
# Low-level numpy morphology, unmixing & harmonic inpainting
# ---------------------------------------------------------------------------

def _dilate_bool(mask: np.ndarray, radius: int = 1) -> np.ndarray:
    """Fast 8-connected binary dilation using pure numpy."""
    out = mask.copy()
    for _ in range(radius):
        p = np.pad(out, 1, mode="edge")
        out = (
            p[0:-2, 0:-2] | p[0:-2, 1:-1] | p[0:-2, 2:]
            | p[1:-1, 0:-2] | p[1:-1, 1:-1] | p[1:-1, 2:]
            | p[2:, 0:-2] | p[2:, 1:-1] | p[2:, 2:]
        )
    return out


def _erode_bool(mask: np.ndarray, radius: int = 1) -> np.ndarray:
    return ~_dilate_bool(~mask, radius=radius)


def _dilate_4(mask: np.ndarray, radius: int = 1) -> np.ndarray:
    out = mask.copy()
    for _ in range(radius):
        p = np.pad(out, 1, mode="edge")
        out = p[1:-1, 1:-1] | p[0:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, 0:-2] | p[1:-1, 2:]
    return out


def _gaussian_blur_f32(arr: np.ndarray, sigma: float) -> np.ndarray:
    """Separable Gaussian blur on 2D or 3D float32 array using pure numpy."""
    if sigma <= 0.05:
        return arr.copy()
    radius = max(1, int(math.ceil(sigma * 3.0)))
    xs = np.arange(-radius, radius + 1, dtype=np.float32)
    kernel = np.exp(-0.5 * (xs / sigma) ** 2)
    kernel /= kernel.sum()

    def _conv1d_axis(data: np.ndarray, axis: int) -> np.ndarray:
        pad_width = [(0, 0)] * data.ndim
        pad_width[axis] = (radius, radius)
        padded = np.pad(data, pad_width, mode="edge")
        acc = np.zeros_like(data, dtype=np.float32)
        for i, w in enumerate(kernel):
            sl = [slice(None)] * data.ndim
            sl[axis] = slice(i, i + data.shape[axis])
            acc += w * padded[tuple(sl)]
        return acc

    tmp = _conv1d_axis(arr.astype(np.float32), 1)
    return _conv1d_axis(tmp, 0)


def _poly_mask(shape: tuple[int, int], points: list[tuple[float, float]]) -> np.ndarray:
    h, w = shape
    im = Image.new("L", (w, h), 0)
    ImageDraw.Draw(im).polygon(points, fill=255)
    return np.array(im, dtype=np.uint8) > 127


def _ellipse_mask(
    shape: tuple[int, int],
    cx: float,
    cy: float,
    rx: float,
    ry: float,
    angle_deg: float = 0.0,
    feather: float = 0.0,
) -> np.ndarray:
    h, w = shape
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    dx = xx - cx
    dy = yy - cy
    rad = math.radians(angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    ux = dx * ca + dy * sa
    uy = -dx * sa + dy * ca
    dist = np.sqrt((ux / max(rx, 1e-4)) ** 2 + (uy / max(ry, 1e-4)) ** 2)
    if feather <= 0.0:
        return dist <= 1.0
    edge = feather / max(min(rx, ry), 1.0)
    return np.clip((1.0 + edge * 0.5 - dist) / max(edge, 1e-4), 0.0, 1.0)


def edge_pad_rgba(rgba: np.ndarray, iters: int = 4) -> np.ndarray:
    """Alpha color bleeding: extend foreground RGB into alpha==0 pixels for clean GL_LINEAR sampling."""
    out = rgba.copy()
    rgb = out[..., :3].astype(np.float32)
    valid = out[..., 3] > 6
    for _ in range(iters):
        if valid.all():
            break
        v_f = valid.astype(np.float32)
        p_rgb = np.pad(rgb * v_f[..., None], ((1, 1), (1, 1), (0, 0)), mode="edge")
        p_w = np.pad(v_f, ((1, 1), (1, 1)), mode="edge")
        sum_rgb = (
            p_rgb[0:-2, 1:-1] + p_rgb[2:, 1:-1] + p_rgb[1:-1, 0:-2] + p_rgb[1:-1, 2:]
            + 0.5 * (p_rgb[0:-2, 0:-2] + p_rgb[0:-2, 2:] + p_rgb[2:, 0:-2] + p_rgb[2:, 2:])
        )
        sum_w = (
            p_w[0:-2, 1:-1] + p_w[2:, 1:-1] + p_w[1:-1, 0:-2] + p_w[1:-1, 2:]
            + 0.5 * (p_w[0:-2, 0:-2] + p_w[0:-2, 2:] + p_w[2:, 0:-2] + p_w[2:, 2:])
        )
        fill = (~valid) & (sum_w > 1e-4)
        rgb[fill] = sum_rgb[fill] / sum_w[fill, None]
        valid = valid | fill
    out[..., :3] = np.clip(np.round(rgb), 0, 255).astype(np.uint8)
    return out


def unmix_white_background(
    rgb_u8: np.ndarray,
    *,
    extra_bg_seeds: tuple[tuple[int, int], ...] = (),
    white_tol: int = 10,
    chroma_tol: int = 8,
    band_width: int = 3,
) -> np.ndarray:
    """Exterior white flood-fill + narrow border Color Unmixing (anti-halo decontamination).

    Solves C_obs = alpha * C_fg + (1 - alpha) * 255 strictly along the 1-3px exterior edge band
    while leaving all interior white highlights, white garments, and sclera 100% intact.
    """
    h, w, _ = rgb_u8.shape
    rgb = rgb_u8.astype(np.float32)

    dist_w = np.max(255.0 - rgb, axis=-1)
    chroma = np.max(rgb, axis=-1) - np.min(rgb, axis=-1)
    is_bg_cand = (dist_w <= float(white_tol)) & (chroma <= float(chroma_tol))

    # 1. Exterior 4-connected flood-fill + explicitly verified enclosed background gap seeds.
    bg = np.zeros((h, w), dtype=np.bool_)
    q: deque[tuple[int, int]] = deque()

    def _enqueue(y: int, x: int) -> None:
        if 0 <= y < h and 0 <= x < w and not bg[y, x] and is_bg_cand[y, x]:
            bg[y, x] = True
            q.append((y, x))

    for x in range(w):
        _enqueue(0, x)
        _enqueue(h - 1, x)
    for y in range(h):
        _enqueue(y, 0)
        _enqueue(y, w - 1)
    for sx, sy in extra_bg_seeds:
        if 0 <= sy < h and 0 <= sx < w and dist_w[sy, sx] <= 8.0 and chroma[sy, sx] <= 6.0:
            _enqueue(sy, sx)

    while q:
        cy, cx = q.popleft()
        if cy > 0 and not bg[cy - 1, cx] and is_bg_cand[cy - 1, cx]:
            bg[cy - 1, cx] = True
            q.append((cy - 1, cx))
        if cy + 1 < h and not bg[cy + 1, cx] and is_bg_cand[cy + 1, cx]:
            bg[cy + 1, cx] = True
            q.append((cy + 1, cx))
        if cx > 0 and not bg[cy, cx - 1] and is_bg_cand[cy, cx - 1]:
            bg[cy, cx - 1] = True
            q.append((cy, cx - 1))
        if cx + 1 < w and not bg[cy, cx + 1] and is_bg_cand[cy, cx + 1]:
            bg[cy, cx + 1] = True
            q.append((cy, cx + 1))

    fg = ~bg
    # 2. Identify concentric edge rings adjacent to bg.
    ring1 = fg & _dilate_bool(bg, 1)
    ring2 = fg & _dilate_bool(bg, 2) & (~ring1)
    ring3 = fg & _dilate_bool(bg, 3) & (~ring1) & (~ring2)
    edge_band = ring1 | ring2 | (ring3 if band_width >= 3 else np.zeros_like(ring1))

    # Core pixels used to estimate uncontaminated foreground outline color C_fg.
    fg_core = fg & (~ring1)
    # Distance from white acts as a high-selectivity outline-lineart affinity weight so bright
    # silver-white hair interior highlights never dilute the true lavender-gray outline color.
    d_vec = 255.0 - rgb
    d_norm = np.sqrt(np.sum(d_vec * d_vec, axis=-1)) / (255.0 * math.sqrt(3.0))
    outline_boost = np.where(ring2, 2.25, 1.0).astype(np.float32)
    core_weight = fg_core.astype(np.float32) * outline_boost * ((0.06 + d_norm) ** 3.6)

    # Multi-radius weighted neighborhood average for C_fg estimation.
    radius = 3
    num = np.zeros_like(rgb)
    den = np.zeros((h, w), dtype=np.float32)
    pad_w = np.pad(core_weight, radius, mode="edge")
    pad_c = np.pad(rgb * core_weight[..., None], ((radius, radius), (radius, radius), (0, 0)), mode="edge")
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            if dx == 0 and dy == 0:
                continue
            r2 = dx * dx + dy * dy
            if r2 > radius * radius + 1:
                continue
            sp_w = 1.0 / (1.0 + 0.80 * r2)
            sl_y = slice(radius + dy, radius + dy + h)
            sl_x = slice(radius + dx, radius + dx + w)
            num += sp_w * pad_c[sl_y, sl_x]
            den += sp_w * pad_w[sl_y, sl_x]

    c_fg = np.where(den[..., None] > 1e-5, num / np.maximum(den[..., None], 1e-5), rgb)

    # 3. Color Unmixing on the edge band:
    #    d_obs = 255 - C_obs, d_fg = 255 - C_fg
    #    alpha = (d_obs . d_fg) / (||d_fg||^2 + eps)
    d_obs = 255.0 - rgb
    d_fg = 255.0 - c_fg
    dot_val = np.sum(d_obs * d_fg, axis=-1)
    denom_sq = np.sum(d_fg * d_fg, axis=-1)
    alpha_est = np.clip(dot_val / np.maximum(denom_sq, 38.0), 0.0, 1.0)

    # Also evaluate chromatic magnitude ratio for ultra-pale edges where d_fg is modest.
    mag_obs = np.sqrt(np.sum(d_obs * d_obs, axis=-1))
    mag_fg = np.sqrt(np.sum(d_fg * d_fg, axis=-1))
    alpha_mag = np.clip(mag_obs / np.maximum(mag_fg, 10.0), 0.0, 1.0)
    alpha_solved = np.minimum(alpha_est, 0.52 * alpha_est + 0.48 * alpha_mag)

    alpha = np.where(fg, 1.0, 0.0).astype(np.float32)
    out_rgb = rgb.copy()

    # Ring 1: primary anti-aliased fringe against white background.
    # Strict unmixing + smooth sub-pixel taper on faint near-white dust (zero dark-BG halo!).
    a1 = alpha_solved.copy()
    a1 = np.where(dist_w <= 26.0, np.minimum(a1, np.clip((dist_w - 9.0) / 19.0, 0.0, 1.0)), a1)
    a1 = np.clip(a1, 0.0, 1.0)
    a1 = np.where(a1 < 0.045, 0.0, a1)

    # Ring 2: gently decontaminate pixels that show clear white mixing compared to C_fg.
    r2_mix = ring2 & (alpha_solved < 0.92) & (dist_w < np.max(d_fg, axis=-1) - 7.0)
    a2 = np.where(r2_mix, np.clip(0.24 + 0.76 * alpha_solved, 0.0, 1.0), 1.0)

    # Ring 3: subtle touch only on bright contaminated outer anti-aliasing.
    r3_mix = ring3 & (alpha_solved < 0.68) & (dist_w < 32.0)
    a3 = np.where(r3_mix, np.clip(0.62 + 0.38 * alpha_solved, 0.0, 1.0), 1.0)

    alpha = np.where(ring1, a1, alpha)
    alpha = np.where(ring2, a2, alpha)
    if band_width >= 3:
        alpha = np.where(ring3, a3, alpha)

    # Solve purified foreground RGB for semi-transparent edge pixels.
    semi = edge_band & (alpha > 0.0) & (alpha < 0.995)
    safe_a = np.maximum(alpha, 0.18)
    c_unmixed = np.clip(255.0 - d_obs / safe_a[..., None], 0.0, 255.0)
    blend_t = np.clip((alpha - 0.28) / 0.46, 0.0, 1.0)[..., None]
    c_clean = blend_t * c_unmixed + (1.0 - blend_t) * c_fg

    # Anti-halo luminance clamp: semi-transparent edge pixels must never stay brighter than
    # their local uncontaminated outline color, eliminating gray-white fringes on #0b1020.
    lum_clean = 0.299 * c_clean[..., 0] + 0.587 * c_clean[..., 1] + 0.114 * c_clean[..., 2]
    lum_fg = 0.299 * c_fg[..., 0] + 0.587 * c_fg[..., 1] + 0.114 * c_fg[..., 2]
    halo_excess = (lum_clean > lum_fg + 3.0) & semi
    clamp_pull = np.clip((lum_clean - (lum_fg + 3.0)) / 18.0, 0.0, 0.96)[..., None]
    c_clean = np.where(halo_excess[..., None], c_clean * (1.0 - clamp_pull) + c_fg * clamp_pull, c_clean)

    out_rgb = np.where(semi[..., None], c_clean, out_rgb)
    # Clean away isolated 1px speckles in bg.
    fg_bin = alpha > 0.05
    p = np.pad(fg_bin.astype(np.uint8), 1, mode="constant")
    nbrs = (
        p[0:-2, 0:-2] + p[0:-2, 1:-1] + p[0:-2, 2:]
        + p[1:-1, 0:-2] + p[1:-1, 2:]
        + p[2:, 0:-2] + p[2:, 1:-1] + p[2:, 2:]
    )
    alpha = np.where(fg_bin & (nbrs == 0), 0.0, alpha)

    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    rgba[..., :3] = np.clip(np.round(out_rgb), 0, 255).astype(np.uint8)
    rgba[..., 3] = np.clip(np.round(alpha * 255.0), 0, 255).astype(np.uint8)
    return edge_pad_rgba(rgba, iters=4)


def harmonic_inpaint(
    rgb_u8: np.ndarray,
    mask: np.ndarray,
    *,
    boundary_valid: np.ndarray | None = None,
    iters: int = 340,
    omega: float = 1.62,
    feather_to_valid_only: bool = True,
) -> np.ndarray:
    """Neumann-Dirichlet Red-Black SOR harmonic inpainting strictly confined to `mask`.

    Pixels outside `mask` are NEVER overwritten with solve values (preserving adjacent hair
    strands & outlines pixel-for-pixel). Non-valid outer neighbors act as zero-flux Neumann
    boundaries so dark outlines or silver hair never bleed into skin (and vice versa).
    """
    if not np.any(mask):
        return rgb_u8.copy()

    ys, xs = np.where(mask)
    y0 = max(0, int(ys.min()) - 6)
    y1 = min(rgb_u8.shape[0], int(ys.max()) + 7)
    x0 = max(0, int(xs.min()) - 6)
    x1 = min(rgb_u8.shape[1], int(xs.max()) + 7)

    sub_rgb = rgb_u8[y0:y1, x0:x1].astype(np.float32).copy()
    sub_mask = mask[y0:y1, x0:x1].copy()
    sh, sw = sub_mask.shape

    ring = _dilate_bool(sub_mask, 3) & (~sub_mask)
    if boundary_valid is not None:
        sub_valid = boundary_valid[y0:y1, x0:x1] & (~sub_mask)
        trusted = ring & sub_valid
        if not np.any(trusted):
            sub_valid = ~sub_mask
            trusted = ring
    else:
        sub_valid = ~sub_mask
        trusted = ring

    mean_col = sub_rgb[trusted].mean(axis=0) if np.any(trusted) else np.array([252.0, 240.0, 238.0], dtype=np.float32)
    sub_rgb[sub_mask] = mean_col

    # Weight mask for 4-connected neighbors: 1.0 inside sub_mask or trusted Dirichlet boundary,
    # 0.0 on untrusted outer pixels (Neumann insulating boundary — zero color bleed!).
    contrib = (sub_mask | sub_valid).astype(np.float32)
    p_w = np.pad(contrib, 1, mode="constant", constant_values=0.0)
    w_up = p_w[0:-2, 1:-1]
    w_dn = p_w[2:, 1:-1]
    w_lt = p_w[1:-1, 0:-2]
    w_rt = p_w[1:-1, 2:]
    w_sum = w_up + w_dn + w_lt + w_rt
    has_nbr = w_sum > 0.5
    safe_sum = np.where(has_nbr, w_sum, 1.0)[..., None]

    yy, xx = np.mgrid[0:sh, 0:sw]
    red = sub_mask & has_nbr & (((yy + xx) & 1) == 0)
    black = sub_mask & has_nbr & (((yy + xx) & 1) == 1)

    for _ in range(iters):
        p = np.pad(sub_rgb, ((1, 1), (1, 1), (0, 0)), mode="edge")
        avg = (
            p[0:-2, 1:-1] * w_up[..., None]
            + p[2:, 1:-1] * w_dn[..., None]
            + p[1:-1, 0:-2] * w_lt[..., None]
            + p[1:-1, 2:] * w_rt[..., None]
        ) / safe_sum
        sub_rgb[red] = sub_rgb[red] + omega * (avg[red] - sub_rgb[red])

        p = np.pad(sub_rgb, ((1, 1), (1, 1), (0, 0)), mode="edge")
        avg = (
            p[0:-2, 1:-1] * w_up[..., None]
            + p[2:, 1:-1] * w_dn[..., None]
            + p[1:-1, 0:-2] * w_lt[..., None]
            + p[1:-1, 2:] * w_rt[..., None]
        ) / safe_sum
        sub_rgb[black] = sub_rgb[black] + omega * (avg[black] - sub_rgb[black])

    # Strictly write ONLY inside sub_mask (plus optional 1px soft blend strictly into trusted pixels,
    # NEVER into hair or dark boundaries outside sub_valid!).
    orig_sub = rgb_u8[y0:y1, x0:x1].astype(np.float32)
    soft_m = _gaussian_blur_f32(sub_mask.astype(np.float32), 0.75)
    if feather_to_valid_only:
        blend_w = np.where(sub_mask, 1.0, np.where(sub_valid, soft_m * 0.35, 0.0))
    else:
        blend_w = np.where(sub_mask, 1.0, soft_m * 0.30)
    blended = blend_w[..., None] * sub_rgb + (1.0 - blend_w[..., None]) * orig_sub

    out = rgb_u8.copy()
    out[y0:y1, x0:x1] = np.clip(np.round(blended), 0, 255).astype(np.uint8)
    return out


def alpha_composite_over(dst_rgba: np.ndarray, src_rgba: np.ndarray, ox: int = 0, oy: int = 0) -> np.ndarray:
    """Porter-Duff src-over-dst compositing in float32 (non-premultiplied RGBA)."""
    out = dst_rgba.copy()
    dh, dw, _ = out.shape
    sh, sw, _ = src_rgba.shape

    x0 = max(0, ox)
    y0 = max(0, oy)
    x1 = min(dw, ox + sw)
    y1 = min(dh, oy + sh)
    if x1 <= x0 or y1 <= y0:
        return out

    sx0 = x0 - ox
    sy0 = y0 - oy
    sx1 = sx0 + (x1 - x0)
    sy1 = sy0 + (y1 - y0)

    src = src_rgba[sy0:sy1, sx0:sx1].astype(np.float32)
    dst = out[y0:y1, x0:x1].astype(np.float32)

    sa = src[..., 3:4] / 255.0
    da = dst[..., 3:4] / 255.0
    oa = sa + da * (1.0 - sa)
    safe_oa = np.maximum(oa, 1e-6)
    orgb = (src[..., :3] * sa + dst[..., :3] * da * (1.0 - sa)) / safe_oa

    res = np.zeros_like(dst)
    res[..., :3] = np.clip(np.round(orgb), 0, 255)
    res[..., 3:4] = np.clip(np.round(oa * 255.0), 0, 255)
    out[y0:y1, x0:x1] = res.astype(np.uint8)
    return out


def tight_crop_rgba(rgba: np.ndarray, pad: int = 4, alpha_thresh: int = 3) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """Return tightly cropped RGBA and its (x, y, w, h) rectangle in source coordinates."""
    ys, xs = np.where(rgba[..., 3] > alpha_thresh)
    if len(xs) == 0:
        return np.zeros((16, 16, 4), dtype=np.uint8), (0, 0, 16, 16)
    h, w, _ = rgba.shape
    x0 = max(0, int(xs.min()) - pad)
    y0 = max(0, int(ys.min()) - pad)
    x1 = min(w, int(xs.max()) + 1 + pad)
    y1 = min(h, int(ys.max()) + 1 + pad)
    crop = edge_pad_rgba(rgba[y0:y1, x0:x1], iters=3)
    return crop, (x0, y0, x1 - x0, y1 - y0)


# ---------------------------------------------------------------------------
# Saber front master: 5-layer facial stack + ahoge + ribbon tails
# ---------------------------------------------------------------------------

def _unmix_dark_feature_over_bg(
    rgb_f: np.ndarray,
    bg_f: np.ndarray,
    feature_mask: np.ndarray,
    *,
    min_delta: float = 10.0,
) -> np.ndarray:
    """Extract a dark/colored lineart feature (lash/mouth) cleanly over an estimated skin/sclera bg."""
    h, w, _ = rgb_f.shape
    diff = bg_f - rgb_f
    mag = np.sqrt(np.sum(np.maximum(diff, 0.0) ** 2, axis=-1))

    # Reference pure dark ink color from strongest pixels inside mask.
    strong = feature_mask & (mag > np.percentile(mag[feature_mask], 70) if np.any(feature_mask) else False)
    if not np.any(strong):
        return np.zeros((h, w, 4), dtype=np.uint8)

    # Estimate local ink color via weighted blur inside feature_mask.
    w_ink = (feature_mask.astype(np.float32)) * (np.clip(mag / 140.0, 0.0, 1.0) ** 2.2)
    num = _gaussian_blur_f32(rgb_f * w_ink[..., None], 2.2)
    den = _gaussian_blur_f32(w_ink, 2.2)
    ink_col = np.where(den[..., None] > 1e-4, num / np.maximum(den[..., None], 1e-4), rgb_f)

    d_obs = bg_f - rgb_f
    d_ink = bg_f - ink_col
    denom = np.sum(d_ink * d_ink, axis=-1)
    alpha = np.clip(np.sum(d_obs * d_ink, axis=-1) / np.maximum(denom, 64.0), 0.0, 1.0)
    alpha = np.where(feature_mask & (mag >= min_delta), alpha, 0.0)
    alpha = np.where(alpha < 0.05, 0.0, alpha)

    # Boost crispness slightly on solid ink strokes.
    alpha = np.clip(alpha * 1.12, 0.0, 1.0)

    safe_a = np.maximum(alpha, 0.22)
    c_unmix = np.clip(bg_f - d_obs / safe_a[..., None], 0.0, 255.0)
    t = np.clip((alpha - 0.20) / 0.45, 0.0, 1.0)[..., None]
    out_rgb = t * c_unmix + (1.0 - t) * ink_col

    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    rgba[..., :3] = np.clip(np.round(out_rgb), 0, 255).astype(np.uint8)
    rgba[..., 3] = np.clip(np.round(alpha * 255.0), 0, 255).astype(np.uint8)
    return edge_pad_rgba(rgba, iters=3)


def _sample_catmull_rom_stroke(
    pts: list[tuple[float, float, float]],
    samples_per_seg: int = 28,
) -> list[tuple[float, float, float]]:
    """Interpolate (x, y, radius) control points into a silky C1-continuous Catmull-Rom spline."""
    if len(pts) < 2:
        return list(pts)
    ext = [pts[0]] + list(pts) + [pts[-1]]
    out: list[tuple[float, float, float]] = []
    for i in range(len(pts) - 1):
        p0, p1, p2, p3 = ext[i], ext[i + 1], ext[i + 2], ext[i + 3]
        for s in range(samples_per_seg + (1 if i == len(pts) - 2 else 0)):
            t = s / samples_per_seg
            t2 = t * t
            t3 = t2 * t
            vals = []
            for k in range(3):
                v = 0.5 * (
                    (2.0 * p1[k])
                    + (-p0[k] + p2[k]) * t
                    + (2.0 * p0[k] - 5.0 * p1[k] + 4.0 * p2[k] - p3[k]) * t2
                    + (-p0[k] + 3.0 * p1[k] - 3.0 * p2[k] + p3[k]) * t3
                )
                vals.append(v)
            out.append((vals[0], vals[1], max(0.35, vals[2])))
    return out


def _draw_aa_tapered_lash_arc(
    w: int,
    h: int,
    pts: list[tuple[float, float, float]],
    *,
    outer_tint_side: str,
    crease_pts: list[tuple[float, float]] | None = None,
    flick_pts: list[tuple[float, float, float]] | None = None,
    ss: int = 4,
) -> np.ndarray:
    """Render an ultra-clean Catmull-Rom anime eyelash curve matching Saber's plum-to-crimson ink."""
    sw, sh = w * ss, h * ss
    alpha_im = Image.new("L", (sw, sh), 0)
    ad = ImageDraw.Draw(alpha_im)

    for stroke in (pts, flick_pts) if flick_pts else (pts,):
        dense = _sample_catmull_rom_stroke(stroke, samples_per_seg=32)
        for x, y, r in dense:
            cx, cy, cr = x * ss, y * ss, max(0.65, r * ss)
            ad.ellipse((cx - cr, cy - cr, cx + cr, cy + cr), fill=255)

    crease_im = Image.new("L", (sw, sh), 0)
    if crease_pts and len(crease_pts) >= 2:
        cd = ImageDraw.Draw(crease_im)
        c_ctrl = [(x, y, 0.52 if (idx == 0 or idx == len(crease_pts) - 1) else 0.78) for idx, (x, y) in enumerate(crease_pts)]
        c_dense = _sample_catmull_rom_stroke(c_ctrl, samples_per_seg=24)
        for x, y, r in c_dense:
            cx, cy, cr = x * ss, y * ss, max(0.45, r * ss)
            cd.ellipse((cx - cr, cy - cr, cx + cr, cy + cr), fill=135)

    a_lash = np.array(alpha_im.resize((w, h), Image.Resampling.LANCZOS), dtype=np.float32) / 255.0
    a_crease = np.array(crease_im.resize((w, h), Image.Resampling.LANCZOS), dtype=np.float32) / 255.0

    # Color gradient matching master lash: deep plum-indigo center -> warm mahogany-crimson outer wing.
    xx = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]
    outer_t = (1.0 - xx) if outer_tint_side == "left" else xx
    wing_mix = np.clip((outer_t - 0.56) / 0.36, 0.0, 1.0)[..., None]

    col_core = np.array([48.0, 34.0, 56.0], dtype=np.float32)
    col_wing = np.array([124.0, 52.0, 58.0], dtype=np.float32)
    col_crease = np.array([154.0, 114.0, 122.0], dtype=np.float32)

    lash_rgb = col_core * (1.0 - wing_mix) + col_wing * wing_mix
    out_a = np.clip(a_lash + a_crease * (1.0 - a_lash), 0.0, 1.0)
    w_l = a_lash[..., None]
    w_c = (a_crease * (1.0 - a_lash))[..., None]
    out_rgb = (lash_rgb * w_l + col_crease * w_c) / np.maximum(w_l + w_c, 1e-4)

    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    rgba[..., :3] = np.clip(np.round(out_rgb), 0, 255).astype(np.uint8)
    rgba[..., 3] = np.clip(np.round(out_a * 255.0), 0, 255).astype(np.uint8)
    return edge_pad_rgba(rgba, iters=3)


def _extract_mouths_and_blush(
    front_rgb: np.ndarray,
    clean_face_rgb: np.ndarray,
    expr_rgb: np.ndarray,
) -> tuple[dict[str, np.ndarray], np.ndarray]:
    """Extract 6 crisp aligned transparent mouths (mouth_0..mouth_5) + soft blush_overlay."""
    # All 6 mouths share a canonical 56x44 canvas whose center (28, 22) maps to front (515, 416).
    mw, mh = 56, 44

    # mouth_0: direct extraction from front master's delicate gentle smile line, slightly clarified
    # so it remains crisp and expressive after WebP encoding and 512x384 downscaling.
    mx0, my0 = 515 - mw // 2, 416 - mh // 2
    sub_f = front_rgb[my0 : my0 + mh, mx0 : mx0 + mw].astype(np.float32)
    sub_bg = clean_face_rgb[my0 : my0 + mh, mx0 : mx0 + mw].astype(np.float32)
    mouth_roi = _ellipse_mask((mh, mw), 28.0, 22.0, 20.0, 10.5)
    m0 = _unmix_dark_feature_over_bg(sub_f, sub_bg, mouth_roi, min_delta=7.5)
    # Harmonize subtle smile stroke opacity & warm plum-rose ink so it never vanishes on soft skin
    m0_f = m0.astype(np.float32)
    m0_a = np.clip((m0_f[..., 3] / 255.0) * 1.28, 0.0, 0.96)
    m0_f[..., 0] = np.clip(m0_f[..., 0] * 0.90, 0, 255)
    m0_f[..., 1] = np.clip(m0_f[..., 1] * 0.86, 0, 255)
    m0_f[..., 2] = np.clip(m0_f[..., 2] * 0.88, 0, 255)
    m0_f[..., 3] = np.round(m0_a * 255.0)
    m0 = edge_pad_rgba(np.clip(m0_f, 0, 255).astype(np.uint8), iters=3)

    def _extract_expr_mouth(
        box: tuple[int, int, int, int],
        target_w: int,
        target_h: int,
        *,
        dy_offset: float = 0.0,
        outline_boost: float = 0.88,
        fill_sat_boost: float = 1.12,
    ) -> np.ndarray:
        """Extract mouth from the official expression sheet card using measured local card background."""
        x0, y0, x1, y1 = box
        patch = expr_rgb[y0:y1, x0:x1].astype(np.float32)
        ph, pw = patch.shape[:2]

        # Measure true local card background color from 2px border frame of patch (avoids pale-gray card residue!)
        border = np.zeros((ph, pw), dtype=np.bool_)
        border[:2, :] = True
        border[-2:, :] = True
        border[:, :2] = True
        border[:, -2:] = True
        card_bg = np.median(patch[border], axis=0)

        # Normalize patch relative to local card_bg -> virtual pure white so unmix_white_background works cleanly
        norm_rgb = np.clip(255.0 - np.maximum(card_bg - patch, 0.0) * (255.0 / np.maximum(card_bg, 180.0)), 0.0, 255.0)
        rgba = unmix_white_background(
            np.round(norm_rgb).astype(np.uint8),
            white_tol=12,
            chroma_tol=9,
            band_width=2,
        )
        # Keep interior peach-pink mouth fill 100% opaque (protect from edge transparency)
        a_f = rgba[..., 3].astype(np.float32) / 255.0
        inner_core = _erode_bool(a_f > 0.35, 1)
        a_f = np.where(inner_core, 1.0, a_f)
        rgba[..., 3] = np.clip(np.round(a_f * 255.0), 0, 255).astype(np.uint8)

        crop, _ = tight_crop_rgba(rgba, pad=2, alpha_thresh=10)
        ch, cw = crop.shape[:2]
        scale = min(target_w / max(cw, 1), target_h / max(ch, 1))
        nw = max(6, int(round(cw * scale)))
        nh = max(4, int(round(ch * scale)))
        pil_c = Image.fromarray(crop, mode="RGBA").resize((nw, nh), Image.Resampling.LANCZOS)
        arr = np.array(pil_c, dtype=np.float32)

        # Clarify warm plum-brown lip outline & silky peach-pink oral cavity for crisp chibi readability
        lum = 0.299 * arr[..., 0] + 0.587 * arr[..., 1] + 0.114 * arr[..., 2]
        is_line = (lum < 185.0) & (arr[..., 3] > 30.0)
        is_fill = (~is_line) & (arr[..., 3] > 90.0)
        arr[..., :3] = np.where(is_line[..., None], np.clip(arr[..., :3] * outline_boost, 0, 255), arr[..., :3])
        if fill_sat_boost != 1.0:
            mean_c = np.mean(arr[..., :3], axis=-1, keepdims=True)
            boosted = mean_c + (arr[..., :3] - mean_c) * fill_sat_boost
            # Keep rosy warmth (avoid chalky white mouth interior)
            boosted[..., 1] *= 0.96
            boosted[..., 2] *= 0.96
            arr[..., :3] = np.where(is_fill[..., None], np.clip(boosted, 0, 255), arr[..., :3])

        # Clean low-alpha halo dust
        arr[..., 3] = np.where(arr[..., 3] < 14.0, 0.0, np.clip(arr[..., 3] * 1.06, 0.0, 255.0))
        canvas = np.zeros((mh, mw, 4), dtype=np.uint8)
        ox = int(round((mw - nw) * 0.5))
        oy = int(round((mh - nh) * 0.5 + dy_offset))
        arr_u8 = np.clip(np.round(arr), 0, 255).astype(np.uint8)
        canvas = alpha_composite_over(canvas, arr_u8, ox, oy)
        return edge_pad_rgba(canvas, iters=3)

    # Exact boxes measured from official expression reference sheet (1536x1024):
    # (550..602, 448..486) big round surprised/open, (644..686, 460..476) serious closed line,
    # (738..762, 456..480) surprised 'o', (548..604, 520..550) cheerful 'a',
    # (636..694, 520..550) big happy grin, (736..764, 522..546) soft tiny open mouth.
    mouths: dict[str, np.ndarray] = {
        "mouth_0": m0,
        "mouth_1": _extract_expr_mouth((734, 520, 766, 548), 16, 14, dy_offset=0.5, outline_boost=0.86, fill_sat_boost=1.18),
        "mouth_2": _extract_expr_mouth((546, 518, 606, 552), 30, 19, dy_offset=1.0, outline_boost=0.85, fill_sat_boost=1.16),
        "mouth_3": _extract_expr_mouth((546, 444, 608, 490), 22, 19, dy_offset=1.0, outline_boost=0.85, fill_sat_boost=1.15),
        "mouth_4": _extract_expr_mouth((634, 518, 696, 552), 35, 22, dy_offset=1.5, outline_boost=0.84, fill_sat_boost=1.18),
        "mouth_5": _extract_expr_mouth((642, 458, 688, 478), 24, 9, dy_offset=0.0, outline_boost=0.82, fill_sat_boost=1.05),
    }

    # Soft cheek blush overlay aligned to front master's left (438, 408) and right (578, 396) cheeks.
    blush_patch = expr_rgb[610:648, 548:772].astype(np.float32)
    local_bg = _gaussian_blur_f32(blush_patch, 5.5)
    stroke_delta = np.maximum(local_bg - blush_patch, 0.0)
    stroke_sig = 0.25 * stroke_delta[..., 0] + 0.45 * stroke_delta[..., 1] + 0.30 * stroke_delta[..., 2]
    stroke_a = np.clip((stroke_sig - 1.6) / 13.5, 0.0, 0.76)

    bh, bw = stroke_a.shape
    hy, hx = np.mgrid[0:bh, 0 : bw // 2].astype(np.float32)
    vig = np.exp(-(((hx - bw * 0.25) / (bw * 0.16)) ** 2 + ((hy - bh * 0.5) / (bh * 0.34)) ** 2))
    left_a = stroke_a[:, : bw // 2] * vig
    right_a = stroke_a[:, bw // 2 :] * vig

    def _to_pink_patch(a_map: np.ndarray, size: tuple[int, int]) -> np.ndarray:
        arr = np.zeros((a_map.shape[0], a_map.shape[1], 4), dtype=np.uint8)
        arr[..., 0] = 244
        arr[..., 1] = 124
        arr[..., 2] = 138
        arr[..., 3] = np.clip(np.round(a_map * 255.0), 0, 255).astype(np.uint8)
        return np.array(Image.fromarray(arr, mode="RGBA").resize(size, Image.Resampling.LANCZOS), dtype=np.uint8)

    left_patch = _to_pink_patch(left_a, (68, 30))
    right_patch = _to_pink_patch(right_a, (68, 30))

    # Full blush overlay canvas covering x: 396..620 (w=224), y: 374..438 (h=64) in 1024 space.
    ov_w, ov_h = 224, 64
    blush_canvas = np.zeros((ov_h, ov_w, 4), dtype=np.uint8)
    yy, xx = np.mgrid[0:ov_h, 0:ov_w].astype(np.float32)
    glow_l = np.exp(-(((xx - 44.0) / 23.0) ** 2 + ((yy - 34.0) / 11.5) ** 2)) * 0.56
    glow_r = np.exp(-(((xx - 180.0) / 23.0) ** 2 + ((yy - 23.0) / 11.5) ** 2)) * 0.56
    edge_guard = (
        np.clip(xx / 10.0, 0.0, 1.0) * np.clip((ov_w - 1.0 - xx) / 10.0, 0.0, 1.0)
        * np.clip(yy / 8.0, 0.0, 1.0) * np.clip((ov_h - 1.0 - yy) / 8.0, 0.0, 1.0)
    )
    glow_a = np.clip((glow_l + glow_r) * edge_guard, 0.0, 0.62)
    glow_a = np.where(glow_a < 0.015, 0.0, glow_a)
    blush_canvas[..., 0] = 250
    blush_canvas[..., 1] = 148
    blush_canvas[..., 2] = 160
    blush_canvas[..., 3] = np.clip(np.round(glow_a * 255.0), 0, 255).astype(np.uint8)
    blush_canvas = alpha_composite_over(blush_canvas, left_patch, 10, 19)
    blush_canvas = alpha_composite_over(blush_canvas, right_patch, 146, 8)
    blush_canvas = edge_pad_rgba(blush_canvas, iters=3)
    return mouths, blush_canvas


def _build_brows() -> dict[str, np.ndarray]:
    """Generate 4 silky Catmull-Rom translucent anime eyebrow overlays aligned to x:400..608, y:280..336 (208x56)."""
    w, h = 208, 56

    def _render_pair(
        l_pts: list[tuple[float, float, float]],
        r_pts: list[tuple[float, float, float]],
        *,
        alpha_scale: float = 195.0,
    ) -> np.ndarray:
        ss = 4
        sw, sh = w * ss, h * ss
        im = Image.new("L", (sw, sh), 0)
        d = ImageDraw.Draw(im)
        for stroke in (l_pts, r_pts):
            dense = _sample_catmull_rom_stroke(stroke, samples_per_seg=28)
            for x, y, r in dense:
                cx, cy, cr = x * ss, y * ss, max(0.55, r * ss)
                d.ellipse((cx - cr, cy - cr, cx + cr, cy + cr), fill=255)
        a = np.array(im.resize((w, h), Image.Resampling.LANCZOS), dtype=np.float32) / 255.0
        rgba = np.zeros((h, w, 4), dtype=np.uint8)
        # Soft lavender-plum matching Saber's translucent original eyebrows seen gently through bangs
        rgba[..., 0] = 136
        rgba[..., 1] = 114
        rgba[..., 2] = 146
        rgba[..., 3] = np.clip(np.round(a * alpha_scale), 0, 255).astype(np.uint8)
        return edge_pad_rgba(rgba, iters=2)

    return {
        "brow_normal": _render_pair(
            [(7, 36, 0.55), (26, 26, 1.05), (47, 23, 1.00), (63, 25, 0.55)],
            [(131, 20, 0.55), (150, 14, 1.00), (173, 15, 1.05), (194, 24, 0.55)],
            alpha_scale=182.0,
        ),
        "brow_happy": _render_pair(
            [(8, 32, 0.50), (27, 21, 1.00), (47, 19, 0.95), (63, 23, 0.50)],
            [(131, 17, 0.50), (150, 10, 0.95), (173, 12, 1.00), (193, 21, 0.50)],
            alpha_scale=185.0,
        ),
        "brow_angry": _render_pair(
            [(10, 25, 0.65), (30, 28, 1.15), (50, 34, 1.25), (67, 40, 0.70)],
            [(128, 36, 0.70), (146, 29, 1.25), (170, 21, 1.15), (192, 17, 0.65)],
            alpha_scale=212.0,
        ),
        "brow_sad": _render_pair(
            [(8, 40, 0.55), (27, 35, 1.05), (48, 27, 1.05), (65, 22, 0.55)],
            [(130, 17, 0.55), (148, 22, 1.05), (171, 29, 1.05), (193, 33, 0.55)],
            alpha_scale=198.0,
        ),
    }


def _build_eye_sparkle() -> np.ndarray:
    """Crisp luminous 4-point star sparkle + ice-blue sub-glint for secondary gaze lag."""
    w, h = 48, 48
    ss = 4
    sw, sh = w * ss, h * ss
    im = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)

    # Soft radiant halo behind 4-point star
    cx, cy = 24 * ss, 16 * ss
    d.ellipse((cx - 11 * ss, cy - 11 * ss, cx + 11 * ss, cy + 11 * ss), fill=(195, 220, 255, 78))
    # Main crisp 4-point star at (24, 16)
    rx, ry = 9.5 * ss, 12.5 * ss
    inner = 2.8 * ss
    star_pts = [
        (cx, cy - ry),
        (cx + inner, cy - inner),
        (cx + rx, cy),
        (cx + inner, cy + inner),
        (cx, cy + ry),
        (cx - inner, cy + inner),
        (cx - rx, cy),
        (cx - inner, cy - inner),
    ]
    d.polygon(star_pts, fill=(255, 255, 255, 252))
    # Secondary side pinpoint catchlight
    dx, dy, dr = 11 * ss, 26 * ss, 2.8 * ss
    d.ellipse((dx - dr, dy - dr, dx + dr, dy + dr), fill=(246, 250, 255, 240))
    # Soft bottom crescent bounce glow
    bx, by = 24 * ss, 36 * ss
    d.ellipse((bx - 8.5 * ss, by - 3.6 * ss, bx + 8.5 * ss, by + 3.6 * ss), fill=(224, 238, 255, 140))

    down = im.resize((w, h), Image.Resampling.LANCZOS)
    return edge_pad_rgba(np.array(down, dtype=np.uint8), iters=2)


def decompose_saber_front(front_rgb: np.ndarray, expr_rgb: np.ndarray) -> dict[str, Any]:
    """Decompose 1024x1024 front master into body_base (L1 Clean Face), L2-L5 face stack, ahoge & ribbon_tails."""
    h, w, _ = front_rgb.shape
    assert (w, h) == (1024, 1024), f"Expected 1024x1024 front master, got {(w, h)}"

    # 1. Master full cutout with upgraded anti-halo Color Unmixing
    full_rgba = unmix_white_background(
        front_rgb,
        extra_bg_seeds=FRONT_EXTRA_BG_SEEDS,
        white_tol=10,
        chroma_tol=8,
        band_width=3,
    )
    rgb_f = front_rgb.astype(np.float32)
    r_c, g_c, b_c = rgb_f[..., 0], rgb_f[..., 1], rgb_f[..., 2]
    lum = 0.299 * r_c + 0.587 * g_c + 0.114 * b_c
    xx_all = np.arange(w, dtype=np.float32)[None, :]
    yy_all = np.arange(h, dtype=np.float32)[:, None]

    # 2. Define pixel-accurate face anatomical regions measured from 4x coordinate grid (grid_front_face.png)
    sclera_l_pts = [
        (417, 372), (422, 364), (430, 358), (440, 354), (452, 352),
        (463, 353), (473, 357), (479, 364), (479, 374), (476, 384),
        (469, 392), (459, 396), (447, 396), (436, 393), (426, 387), (420, 379),
    ]
    sclera_r_pts = [
        (541, 352), (549, 344), (559, 340), (571, 338), (583, 340),
        (594, 345), (602, 353), (603, 361), (599, 371), (591, 379),
        (580, 384), (567, 385), (555, 382), (546, 375), (541, 365),
    ]
    sclera_l_mask = _poly_mask((h, w), sclera_l_pts)
    sclera_r_mask = _poly_mask((h, w), sclera_r_pts)

    # Pure warm skin & clean cool silver hair boundary classifiers
    skin_valid = (
        (r_c >= 224.0) & (g_c >= 194.0) & (b_c >= 188.0)
        & ((r_c - b_c) >= 4.0) & ((r_c - g_c) >= 2.0)
        & ((r_c + g_c + b_c) > 580.0)
    )
    hair_valid = (
        (lum >= 198.0) & ((b_c - r_c) >= -3.0) & (full_rgba[..., 3] > 200)
    )

    # 3. Build browless_rgb FIRST: cleanly erase the static translucent purple eyebrows drawn across
    #    both forehead skin slits AND silver bangs so brow_angry/sad/happy NEVER double-brow!
    brow_band_im = Image.new("L", (w, h), 0)
    bbd = ImageDraw.Draw(brow_band_im)
    for stroke_pts in (
        [(405, 319), (424, 307), (444, 303), (461, 305)],
        [(527, 299), (546, 292), (568, 293), (589, 302), (598, 309)],
    ):
        dense = _sample_catmull_rom_stroke([(x, y, 3.2) for x, y in stroke_pts], samples_per_seg=24)
        for bx, by, br in dense:
            bbd.ellipse((bx - br, by - br, bx + br, by + br), fill=255)
    brow_band = np.array(brow_band_im, dtype=np.uint8) > 127

    # Isolate actual darker lavender-plum brow ink pixels inside the narrow 6px brow band
    # (preserve bright silver highlights and deep V-gap hair outline pixels!)
    local_bg_brow = _gaussian_blur_f32(rgb_f, 4.2)
    brow_drop = np.max(local_bg_brow - rgb_f, axis=-1)
    # Exclude major diagonal forehead V-slit dark hair outlines where drop is steep near the slit edge
    vslit_edge_l = _poly_mask((h, w), [(436, 292), (444, 292), (434, 316), (427, 316)])
    vslit_edge_r = _poly_mask((h, w), [(554, 286), (566, 286), (579, 308), (567, 308)])
    brow_ink = brow_band & (brow_drop > 11.0) & (lum < 228.0) & (~vslit_edge_l) & (~vslit_edge_r)
    brow_ink = _dilate_4(brow_ink, 1) & brow_band & (~vslit_edge_l) & (~vslit_edge_r)

    # Forehead visible skin slits (clean V-gaps measured on grid_front_face.png)
    forehead_slit_l = _poly_mask((h, w), [(424, 336), (440, 278), (448, 294), (456, 336)])
    forehead_slit_r = _poly_mask((h, w), [(536, 330), (539, 258), (568, 296), (596, 326), (548, 334)])
    brow_on_skin = brow_ink & (forehead_slit_l | forehead_slit_r) & ((r_c - b_c) > 3.0)
    brow_on_hair = brow_ink & (~brow_on_skin)

    browless_rgb = harmonic_inpaint(
        front_rgb,
        brow_on_hair,
        boundary_valid=hair_valid & (~brow_ink),
        iters=240,
        feather_to_valid_only=True,
    )
    browless_rgb = harmonic_inpaint(
        browless_rgb,
        brow_on_skin,
        boundary_valid=skin_valid & (~brow_ink),
        iters=200,
        feather_to_valid_only=True,
    )

    # 4. Extract ultra-clean L5 front_bangs_overlay from browless_rgb:
    #    ZERO boxy frame edges, ZERO dark speckle holes at bang tips, ZERO static brows!
    #    Exact bang-lock silhouette traced from 4x grid_front_face.png:
    #      - Left temple hair lock framing left eye outer corner
    #      - Central sculpted 3-tip bangs descending between & over inner eyes
    #      - Right temple hair lock framing right eye outer corner
    bangs_center_poly = _poly_mask((h, w), [
        (444, 258), (539, 258), (542, 290), (536, 322), (538, 344),
        (531, 353), (517, 352), (506, 345), (496, 355), (484, 356),
        (476, 350), (464, 334), (452, 310), (444, 282),
    ])
    bangs_left_lock = _poly_mask((h, w), [
        (398, 260), (438, 260), (440, 280), (428, 316), (416, 346),
        (408, 360), (400, 360), (398, 326),
    ])
    bangs_right_lock = _poly_mask((h, w), [
        (542, 260), (618, 260), (618, 340), (608, 338), (596, 322),
        (578, 304), (558, 284), (542, 268),
    ])
    wispy_l = _poly_mask((h, w), [(464, 326), (474, 336), (484, 352), (478, 355), (468, 344), (458, 328)])
    wispy_r = _poly_mask((h, w), [(578, 300), (596, 316), (608, 333), (602, 338), (586, 322), (572, 308)])
    bangs_raw_poly = bangs_center_poly | bangs_left_lock | bangs_right_lock | wispy_l | wispy_r

    # Carve out eyes/eyelashes strictly beneath the bang tips; NEVER erode bright silver hair cores!
    is_dark_lash_bg = (lum < 118.0) & ((r_c - b_c) > -14.0) & (yy_all >= 324.0)
    eye_carve_l = _ellipse_mask((h, w), 450.0, 372.0, 29.0, 21.5)
    eye_carve_r = _ellipse_mask((h, w), 570.0, 359.0, 30.0, 22.0)
    bangs_solid = bangs_raw_poly & (~is_dark_lash_bg) & (~eye_carve_l) & (~eye_carve_r)

    # Only along the bottom 4px fringe of the bang silhouette, softly feather warm peach skin pixels
    # so the sculpted bang tips blend cleanly onto forehead/nose skin without a single dark speckle!
    br_f = browless_rgb.astype(np.float32)
    br_r, br_g, br_b = br_f[..., 0], br_f[..., 1], br_f[..., 2]
    bangs_edge_band = bangs_solid & (~_erode_bool(bangs_solid, 4)) & (yy_all >= 294.0)
    warm_skin_edge = np.clip(((br_r - br_b) - 8.0) / 8.0, 0.0, 1.0) * np.clip((br_r - 224.0) / 18.0, 0.0, 1.0)
    bangs_alpha = bangs_solid.astype(np.float32)
    bangs_alpha = np.where(bangs_edge_band, bangs_alpha * (1.0 - 0.85 * warm_skin_edge), bangs_alpha)

    # Smooth curved crown merge fade (NO harsh rectangular box edge!)
    top_curve_y = 262.0 + 0.0008 * ((xx_all - 508.0) ** 2)
    top_fade = np.clip((yy_all - top_curve_y) / 18.0, 0.0, 1.0)
    side_fade = np.clip((xx_all - 398.0) / 14.0, 0.0, 1.0) * np.clip((618.0 - xx_all) / 14.0, 0.0, 1.0)
    bangs_alpha = _gaussian_blur_f32(bangs_alpha, 0.65) * top_fade * side_fade
    bangs_alpha = np.where(bangs_alpha < 0.04, 0.0, np.clip(bangs_alpha, 0.0, 1.0))

    front_bangs_full = np.zeros((h, w, 4), dtype=np.uint8)
    front_bangs_full[..., :3] = browless_rgb
    front_bangs_full[..., 3] = np.clip(np.round(bangs_alpha * 255.0), 0, 255).astype(np.uint8)
    front_bangs_crop, front_bangs_rect = tight_crop_rgba(front_bangs_full, pad=4)

    # 5. Build porcelain L1 Clean Face on browless_rgb:
    #    - Skin-zone eye sockets & mouth are repaired STRICTLY with trusted warm skin boundary.
    #    - The tiny crimson outer lash wings crossing over the left/right silver temple hair locks
    #      are repaired STRICTLY with trusted silver hair boundary -> 100% crisp temple hair, ZERO muddy smear!
    erase_l_skin_poly = _poly_mask((h, w), [
        (410, 366), (416, 354), (423, 343), (442, 336), (464, 338),
        (478, 349), (484, 364), (481, 384), (470, 398), (447, 400),
        (427, 394), (415, 381),
    ])
    erase_r_skin_poly = _poly_mask((h, w), [
        (534, 353), (540, 335), (557, 322), (582, 322), (595, 326),
        (602, 336), (604, 356), (600, 372), (588, 386), (566, 389),
        (546, 383), (538, 368),
    ])
    # Tiny zones where the outer mahogany-crimson lash tips overlap the cool silver temple hair locks
    outer_lash_hair_l_zone = _poly_mask((h, w), [(394, 364), (414, 360), (415, 382), (402, 378), (394, 373)])
    outer_lash_hair_r_zone = _poly_mask((h, w), [(601, 331), (622, 338), (620, 352), (602, 356)])
    is_outer_crimson_lash = (lum < 168.0) & ((r_c - b_c) > 4.0)
    erase_lash_on_hair_l = _dilate_4(outer_lash_hair_l_zone & is_outer_crimson_lash, 1) & outer_lash_hair_l_zone
    erase_lash_on_hair_r = _dilate_4(outer_lash_hair_r_zone & is_outer_crimson_lash, 1) & outer_lash_hair_r_zone

    # Protect cool silver temple hair locks strictly outside the skin eye sockets
    side_hair_shield = ((xx_all < 414.0) | (xx_all > 602.0)) & (lum > 142.0) & ((b_c - r_c) >= -4.0)
    erase_l_mask = erase_l_skin_poly & (~side_hair_shield) & (~erase_lash_on_hair_l)
    erase_r_mask = erase_r_skin_poly & (~side_hair_shield) & (~erase_lash_on_hair_r)
    erase_mouth_mask = _ellipse_mask((h, w), 515.0, 416.0, 21.0, 10.5)

    # First repair the tiny lash wings crossing temple hair using ONLY pure silver temple hair!
    clean_rgb = harmonic_inpaint(
        browless_rgb,
        erase_lash_on_hair_l,
        boundary_valid=hair_valid & (~erase_lash_on_hair_l) & (~erase_l_skin_poly),
        iters=220,
        feather_to_valid_only=True,
    )
    clean_rgb = harmonic_inpaint(
        clean_rgb,
        erase_lash_on_hair_r,
        boundary_valid=hair_valid & (~erase_lash_on_hair_r) & (~erase_r_skin_poly),
        iters=220,
        feather_to_valid_only=True,
    )
    # Then repair left/right skin eye sockets & mouth strictly within skin using pure skin boundary!
    clean_rgb = harmonic_inpaint(
        clean_rgb,
        erase_l_mask,
        boundary_valid=skin_valid & (~erase_l_mask),
        iters=400,
        feather_to_valid_only=True,
    )
    clean_rgb = harmonic_inpaint(
        clean_rgb,
        erase_r_mask,
        boundary_valid=skin_valid & (~erase_r_mask),
        iters=400,
        feather_to_valid_only=True,
    )
    clean_rgb = harmonic_inpaint(
        clean_rgb,
        erase_mouth_mask,
        boundary_valid=skin_valid & (~erase_mouth_mask),
        iters=260,
        feather_to_valid_only=True,
    )

    # Skin-matched eyelid curtain patches sampled directly from L1 Clean Face for smooth blink lowering
    def _make_lid_skin_patch(box: tuple[int, int, int, int], sclera_m: np.ndarray) -> tuple[np.ndarray, tuple[int, int, int, int]]:
        x0, y0, x1, y1 = box
        patch = np.zeros((y1 - y0, x1 - x0, 4), dtype=np.uint8)
        patch[..., :3] = clean_rgb[y0:y1, x0:x1]
        m = _dilate_bool(sclera_m[y0:y1, x0:x1], 5).astype(np.float32)
        m = _gaussian_blur_f32(m, 1.4)
        patch[..., 3] = np.clip(np.round(m * 255.0), 0, 255).astype(np.uint8)
        return edge_pad_rgba(patch, iters=3), (x0, y0, x1 - x0, y1 - y0)

    lid_skin_l, lid_skin_l_rect = _make_lid_skin_patch((406, 336, 488, 404), sclera_l_mask)
    lid_skin_r, lid_skin_r_rect = _make_lid_skin_patch((534, 322, 616, 392), sclera_r_mask)

    # 6. Build L2 Eye White (Sclera + Alpha Clipping Mask) directly aligned to master eye sockets
    def _make_sclera_layer(
        sclera_m: np.ndarray,
        top_y: float,
        bot_y: float,
    ) -> tuple[np.ndarray, tuple[int, int, int, int]]:
        soft_m = _gaussian_blur_f32(sclera_m.astype(np.float32), 0.90)
        soft_m = np.clip((soft_m - 0.12) / 0.78, 0.0, 1.0)
        yy = np.arange(h, dtype=np.float32)[:, None]
        ty = np.clip((yy - top_y) / max(bot_y - top_y, 1.0), 0.0, 1.0)
        shade_t = np.clip((0.36 - ty) / 0.36, 0.0, 1.0) ** 1.4
        top_col = np.array([214.0, 206.0, 230.0], dtype=np.float32)
        mid_col = np.array([252.0, 250.0, 255.0], dtype=np.float32)
        col = mid_col * (1.0 - shade_t[..., None]) + top_col * shade_t[..., None]
        bot_rim = np.clip((ty - 0.88) / 0.12, 0.0, 1.0)
        rim_col = np.array([228.0, 218.0, 236.0], dtype=np.float32)
        col = col * (1.0 - 0.42 * bot_rim[..., None]) + rim_col * (0.42 * bot_rim[..., None])

        full_s = np.zeros((h, w, 4), dtype=np.uint8)
        full_s[..., :3] = np.clip(np.round(col), 0, 255).astype(np.uint8)
        full_s[..., 3] = np.clip(np.round(soft_m * 255.0), 0, 255).astype(np.uint8)
        return tight_crop_rgba(full_s, pad=4)

    eye_white_l, eye_white_l_rect = _make_sclera_layer(sclera_l_mask, 351.0, 397.0)
    eye_white_r, eye_white_r_rect = _make_sclera_layer(sclera_r_mask, 337.0, 385.0)

    # 7. Build L3 Pure Starlight Irises (extracted directly from master pixels + smooth upper rim completion)
    def _extract_starlight_iris(
        cx: float,
        cy: float,
        rx: float,
        ry: float,
        angle_deg: float,
    ) -> tuple[np.ndarray, tuple[int, int, int, int]]:
        ell_a = _ellipse_mask((h, w), cx, cy, rx, ry, angle_deg=angle_deg, feather=1.8)
        ell_bin = ell_a > 0.05

        yy, _ = np.mgrid[0:h, 0:w].astype(np.float32)
        top_zone = ell_bin & (yy < cy - ry * 0.46)
        lash_occl = top_zone & (lum < 86.0) & ((b_c - r_c) < 34.0)
        lash_occl = _dilate_4(lash_occl, 1) & top_zone & ((b_c - r_c) < 42.0)

        iris_rgb = front_rgb.copy()
        if np.any(lash_occl):
            iris_top_valid = ell_bin & (~lash_occl) & ((b_c - r_c) >= 22.0) & (yy < cy - ry * 0.14)
            iris_rgb = harmonic_inpaint(iris_rgb, lash_occl, boundary_valid=iris_top_valid, iters=180)
            sub_y = np.clip((cy - ry * 0.55 - yy) / (ry * 0.45), 0.0, 1.0)
            deep_rim = np.array([56.0, 54.0, 130.0], dtype=np.float32)
            cur = iris_rgb.astype(np.float32)
            blend = (lash_occl.astype(np.float32) * (0.28 + 0.42 * sub_y))[..., None]
            iris_rgb = np.clip(np.round(cur * (1.0 - blend) + deep_rim * blend), 0, 255).astype(np.uint8)

        iris_full = np.zeros((h, w, 4), dtype=np.uint8)
        iris_full[..., :3] = iris_rgb
        iris_full[..., 3] = np.clip(np.round(ell_a * 255.0), 0, 255).astype(np.uint8)
        return tight_crop_rgba(iris_full, pad=4)

    iris_l, iris_l_rect = _extract_starlight_iris(455.5, 374.5, 21.6, 22.8, angle_deg=-7.0)
    iris_r, iris_r_rect = _extract_starlight_iris(567.5, 361.5, 21.8, 23.6, angle_deg=-7.0)
    eye_sparkle = _build_eye_sparkle()

    # 8. Build L4 Upper Eyelids (master-exact lashes with clean crease, zero stray speckles)
    #    + graceful Catmull-Rom closed & smiling eyes matching official expression sheet!
    ref_behind_lash = clean_rgb.astype(np.float32)
    ref_behind_lash = np.where(sclera_l_mask[..., None] | sclera_r_mask[..., None], 246.0, ref_behind_lash)

    lash_l_poly = _poly_mask((h, w), [
        (395, 372), (402, 362), (416, 353), (422, 344), (443, 336),
        (466, 338), (481, 354), (483, 363), (477, 365), (464, 355),
        (446, 353), (430, 360), (421, 371), (428, 383), (424, 387),
        (414, 379), (404, 375),
    ])
    lash_r_poly = _poly_mask((h, w), [
        (534, 355), (539, 337), (557, 322), (582, 322), (597, 326),
        (609, 338), (622, 344), (617, 349), (606, 354), (601, 367),
        (595, 371), (595, 355), (585, 343), (568, 339), (552, 343),
        (540, 356),
    ])
    not_iris_l = ~(_ellipse_mask((h, w), 455.5, 374.5, 20.6, 21.8, angle_deg=-7.0) & ((b_c - r_c) > 22.0))
    not_iris_r = ~(_ellipse_mask((h, w), 567.5, 361.5, 20.8, 22.4, angle_deg=-7.0) & ((b_c - r_c) > 22.0))
    not_pale_hair = ~((lum > 184.0) & ((b_c - r_c) >= 0.0))

    lash_l_mask = lash_l_poly & not_iris_l & not_pale_hair
    lash_r_mask = lash_r_poly & not_iris_r & not_pale_hair

    eyelid_l_full = _unmix_dark_feature_over_bg(rgb_f, ref_behind_lash, lash_l_mask, min_delta=20.0)
    eyelid_r_full = _unmix_dark_feature_over_bg(rgb_f, ref_behind_lash, lash_r_mask, min_delta=20.0)
    eyelid_l, eyelid_l_rect = tight_crop_rgba(eyelid_l_full, pad=4)
    eyelid_r, eyelid_r_rect = tight_crop_rgba(eyelid_r_full, pad=4)

    # Graceful Catmull-Rom closed eyelashes (100% blink & sleeping) with delicate upturned outer wing flick
    eye_closed_l = _draw_aa_tapered_lash_arc(
        94, 52,
        [(11, 25, 0.7), (22, 30.5, 2.0), (42, 34.5, 2.65), (61, 33.0, 2.2), (76, 27.5, 1.35), (84, 23.5, 0.65)],
        outer_tint_side="left",
        flick_pts=[(22, 30.0, 1.6), (13, 27.5, 1.0), (6, 23.5, 0.45)],
        crease_pts=[(27, 18.5), (46, 15.5), (66, 17.5)],
    )
    eye_closed_l_rect = (394, 346, 94, 52)

    eye_closed_r = _draw_aa_tapered_lash_arc(
        94, 52,
        [(10, 24.5, 0.65), (20, 28.5, 1.35), (37, 32.5, 2.2), (56, 31.5, 2.65), (73, 25.5, 2.0), (83, 19.5, 0.7)],
        outer_tint_side="right",
        flick_pts=[(72, 25.5, 1.6), (81, 22.0, 1.0), (88, 17.5, 0.45)],
        crease_pts=[(26, 17.5), (46, 13.5), (66, 15.0)],
    )
    eye_closed_r_rect = (534, 332, 94, 52)

    # Delicate anime crescent smiling eyes matching official expression sheet ('开心' — slender graceful arch + subtle outer lash flick!)
    eye_smile_l = _draw_aa_tapered_lash_arc(
        94, 52,
        [(12, 32.5, 0.7), (24, 24.0, 2.05), (43, 19.0, 2.75), (61, 20.5, 2.35), (75, 26.5, 1.45), (83, 31.5, 0.65)],
        outer_tint_side="left",
        flick_pts=[(22, 25.5, 1.5), (14, 24.5, 0.95), (7, 21.5, 0.45)],
        crease_pts=[(29, 12.5), (47, 10.5), (65, 13.0)],
    )
    eye_smile_l_rect = (394, 344, 94, 52)

    eye_smile_r = _draw_aa_tapered_lash_arc(
        94, 52,
        [(11, 31.0, 0.65), (20, 24.5, 1.45), (37, 18.5, 2.35), (55, 17.0, 2.75), (72, 21.5, 2.05), (83, 28.5, 0.7)],
        outer_tint_side="right",
        flick_pts=[(72, 22.0, 1.5), (80, 20.5, 0.95), (87, 17.0, 0.45)],
        crease_pts=[(27, 11.5), (47, 8.5), (66, 11.0)],
    )
    eye_smile_r_rect = (534, 330, 94, 52)

    # 9. Extract 6 crisp aligned mouths + soft blush overlay + 4 smooth brow differentials
    mouths, blush_overlay = _extract_mouths_and_blush(front_rgb, clean_rgb, expr_rgb)
    blush_rect = (396, 374, blush_overlay.shape[1], blush_overlay.shape[0])
    mouth_dst_rect = (515 - 28, 416 - 22, 56, 44)
    brows = _build_brows()
    brow_dst_rect = (400, 280, 208, 56)

    # 10. Separate high-amplitude physics parts: ahoge (z=45) & ribbon_tails (z=10 BEHIND body_base!)
    # --- AHOGE (top cowlick, root locked at (506, 134)) ---
    ahoge_above_head = _poly_mask((h, w), [
        (356, 176), (360, 120), (415, 76), (508, 76), (528, 118),
        (518, 126), (504, 124), (484, 123), (446, 134), (402, 158), (382, 176),
    ])
    ahoge_root_wedge = _poly_mask((h, w), [
        (498, 122), (522, 122), (518, 140), (505, 148), (499, 142),
    ])
    ahoge_mask = (ahoge_above_head | ahoge_root_wedge) & (full_rgba[..., 3] > 2)

    ahoge_full = np.zeros((h, w, 4), dtype=np.uint8)
    ahoge_full[ahoge_mask] = full_rgba[ahoge_mask]
    root_fade = np.where(ahoge_root_wedge, np.clip((149.0 - yy_all) / 14.0, 0.0, 1.0), 1.0)
    ahoge_full[..., 3] = np.clip(np.round(ahoge_full[..., 3].astype(np.float32) * root_fade), 0, 255).astype(np.uint8)
    ahoge_crop, ahoge_rect = tight_crop_rgba(ahoge_full, pad=4)

    # --- RIBBON TAILS (right navy twin ribbons behind right hair, zOrder=10 < body_base=20) ---
    # Exact boundary between right silver hair tips & front navy ribbon traced on 3x grid_front_ribbon.png!
    ribbon_zone = _poly_mask((h, w), [
        (652, 254), (698, 254), (712, 274), (748, 304), (738, 344),
        (794, 434), (794, 526), (748, 526), (754, 448), (722, 408),
        (726, 468), (680, 496), (672, 488), (696, 444), (694, 404),
        (680, 354), (664, 302), (650, 266),
    ])
    is_silver_hair = (r_c > 168.0) & (g_c > 166.0) & (b_c > 198.0) & ((r_c - b_c) < 6.0)
    ribbon_raw = ribbon_zone & (full_rgba[..., 3] > 2) & (~is_silver_hair)
    # Close tiny interior gold-star highlight specks inside the navy ribbon
    ribbon_closed = _erode_bool(_dilate_bool(ribbon_raw, 4), 4)
    ribbon_core = (ribbon_raw | (ribbon_closed & ribbon_zone)) & (full_rgba[..., 3] > 2) & (~is_silver_hair)

    # Add 12px tucked Overbleed strictly BEHIND bow knot (top) & right hair edge (left)
    # using clean deep navy ribbon ink (zero white hair fringe!) so +/-16deg sway never exposes a gap!
    ribbon_root_top = _poly_mask((h, w), [(654, 244), (696, 244), (698, 264), (654, 264)]) & (full_rgba[..., 3] > 2)
    # Left-side tucked overbleed extending 12px behind right hair (x: 644..696, y: 262..452)
    left_tuck_zone = _poly_mask((h, w), [
        (642, 260), (666, 260), (702, 396), (702, 456), (682, 456),
        (676, 400), (654, 312), (642, 272),
    ])
    ribbon_tuck = _dilate_bool(ribbon_core, 11) & left_tuck_zone & (~ribbon_core)
    ribbon_tuck = ribbon_tuck & (full_rgba[..., 3] > 20)

    rb_rgba = np.zeros((h, w, 4), dtype=np.uint8)
    # Start with clean core ribbon pixels
    rb_core_f = full_rgba[..., :3].astype(np.float32)
    # Fill tucked overbleed with smooth local deep navy ribbon color (never silver hair!)
    navy_ref = ribbon_core & (lum < 135.0) & ((b_c - r_c) > 12.0)
    rb_filled_rgb = harmonic_inpaint(
        full_rgba[..., :3],
        ribbon_tuck,
        boundary_valid=navy_ref,
        iters=160,
        feather_to_valid_only=True,
    )
    # Guard: ensure zero bright white hair tint creeps into ribbon_tuck
    navy_fallback = np.array([46.0, 56.0, 108.0], dtype=np.float32)
    rb_f = rb_filled_rgb.astype(np.float32)
    rb_lum = 0.299 * rb_f[..., 0] + 0.587 * rb_f[..., 1] + 0.114 * rb_f[..., 2]
    rb_f = np.where((ribbon_tuck & (rb_lum > 140.0))[..., None], navy_fallback, rb_f)

    # Also clean any 1px pale silver hair fringe clinging to the left side of ribbon_core
    left_fringe = ribbon_core & _dilate_bool(is_silver_hair, 2) & (lum > 148.0) & ((r_c - b_c) < 4.0)
    rb_f = np.where(left_fringe[..., None], navy_fallback, rb_f)

    ribbon_all = ribbon_core | ribbon_root_top | ribbon_tuck
    rb_soft = _gaussian_blur_f32(ribbon_all.astype(np.float32), 0.65)
    rb_a = np.where(ribbon_core | ribbon_root_top, np.minimum(full_rgba[..., 3].astype(np.float32), rb_soft * 255.0), rb_soft * 255.0)
    rb_top_fade = np.clip((yy_all - 244.0) / 12.0, 0.0, 1.0)
    rb_rgba[..., :3] = np.clip(np.round(rb_f), 0, 255).astype(np.uint8)
    rb_rgba[..., 3] = np.clip(np.round(rb_a * rb_top_fade), 0, 255).astype(np.uint8)
    ribbon_crop, ribbon_rect = tight_crop_rgba(rb_rgba, pad=4)

    # 11. Assemble body_base (full_rgba with L1 Clean Face, browless forehead, ahoge cleared & healed,
    #     and ALL navy ribbon tails cleanly stripped right along the natural curved silver hair silhouette!
    #     ZERO x<=702 vertical cut edge and ZERO muddy lilac halo!)
    body_rgba = full_rgba.copy()
    face_box = np.zeros((h, w), dtype=np.bool_)
    face_box[256:450, 385:635] = True
    body_rgba[..., :3] = np.where(face_box[..., None], clean_rgb, body_rgba[..., :3])

    # Remove exterior ahoge pixels cleanly from body_base & heal crown root
    ahoge_clear = ahoge_above_head & (~_poly_mask((h, w), [
        (430, 146), (465, 128), (506, 123), (530, 126), (530, 165), (430, 165),
    ]))
    body_rgba[ahoge_clear, 3] = 0
    crown_heal = _poly_mask((h, w), [(498, 124), (522, 125), (518, 144), (502, 146)])
    body_rgba[..., :3] = harmonic_inpaint(
        body_rgba[..., :3],
        crown_heal,
        boundary_valid=(body_rgba[..., 3] > 200) & (~crown_heal),
        iters=180,
        feather_to_valid_only=True,
    )

    # Cleanly remove ALL navy ribbon pixels (and bright ribbon star highlights!) below bow knot (y >= 262)
    # from body_base while keeping every single silver hair lock & its crisp lavender outline 100% intact!
    ribbon_clear_broad = _poly_mask((h, w), [
        (652, 263), (722, 263), (812, 300), (812, 540), (664, 540),
        (670, 480), (696, 444), (694, 396), (676, 336), (656, 286), (648, 268),
    ])
    # Exact geometric right-hair contour boundary (strictly excludes ribbon star glints outside hair!)
    right_hair_contour = _poly_mask((h, w), [
        (610, 248), (646, 248), (654, 282), (668, 326), (682, 366),
        (692, 404), (696, 444), (686, 468), (640, 476), (610, 476),
    ])
    right_hair_body = is_silver_hair & right_hair_contour & (body_rgba[..., 3] > 20)
    right_hair_keep = _dilate_4(right_hair_body, 1) & _dilate_4(right_hair_contour, 1)
    ribbon_erase_on_body = (ribbon_core | ribbon_clear_broad) & (yy_all >= 263.0) & (~right_hair_keep)

    # Softly erase ribbon pixels and gently de-navy any 1px dark blue bleed right on the outer edge of right_hair_keep
    erase_soft = _gaussian_blur_f32(ribbon_erase_on_body.astype(np.float32), 0.65)
    body_rgba[..., 3] = np.clip(
        np.round(body_rgba[..., 3].astype(np.float32) * (1.0 - np.clip(erase_soft * 1.15, 0.0, 1.0))),
        0,
        255,
    ).astype(np.uint8)
    # Neutralize any tiny dark navy bleed on the 1px contour directly adjacent to the erased ribbon
    seam_bleed = right_hair_keep & _dilate_bool(ribbon_erase_on_body, 2) & (lum < 145.0) & ((b_c - r_c) > 14.0)
    if np.any(seam_bleed):
        # Replace dark navy bleed with Saber's natural soft lavender hair outline (#9c98bc)
        outline_lilac = np.array([156, 152, 188], dtype=np.uint8)
        body_rgba[seam_bleed, :3] = outline_lilac

    body_rgba = edge_pad_rgba(body_rgba, iters=4)
    body_crop, body_rect = tight_crop_rgba(body_rgba, pad=5)

    return {
        "full_rgba": full_rgba,
        "body_base_full": body_rgba,
        "sprites": {
            "body_base": (body_crop, body_rect),
            "front_bangs_overlay": (front_bangs_crop, front_bangs_rect),
            "ahoge": (ahoge_crop, ahoge_rect),
            "ribbon_tails": (ribbon_crop, ribbon_rect),
            "eye_white_left": (eye_white_l, eye_white_l_rect),
            "eye_white_right": (eye_white_r, eye_white_r_rect),
            "iris_left": (iris_l, iris_l_rect),
            "iris_right": (iris_r, iris_r_rect),
            "eye_sparkle": (eye_sparkle, (431, 350, 48, 48)),
            "eyelid_left": (eyelid_l, eyelid_l_rect),
            "eyelid_right": (eyelid_r, eyelid_r_rect),
            "eyelid_skin_left": (lid_skin_l, lid_skin_l_rect),
            "eyelid_skin_right": (lid_skin_r, lid_skin_r_rect),
            "eye_closed_left": (eye_closed_l, eye_closed_l_rect),
            "eye_closed_right": (eye_closed_r, eye_closed_r_rect),
            "eye_closed_smile_left": (eye_smile_l, eye_smile_l_rect),
            "eye_closed_smile_right": (eye_smile_r, eye_smile_r_rect),
            "blush_overlay": (blush_overlay, blush_rect),
            **{k: (v, mouth_dst_rect) for k, v in mouths.items()},
            **{k: (v, brow_dst_rect) for k, v in brows.items()},
        },
        "eye_geometry": {
            "left": {
                "center": [455.5, 374.5],
                "irisRadius": [21.6, 22.8],
                "scleraCenter": [448.0, 374.0],
                "maxGazeOffset": [8.5, 5.5],
                "angleDeg": -7.0,
                "eyelidTopY": 348.0,
                "eyelidClosedY": 376.0,
            },
            "right": {
                "center": [567.5, 361.5],
                "irisRadius": [21.8, 23.6],
                "scleraCenter": [572.0, 361.0],
                "maxGazeOffset": [8.5, 5.5],
                "angleDeg": -7.0,
                "eyelidTopY": 334.0,
                "eyelidClosedY": 362.0,
            },
        },
    }


# ---------------------------------------------------------------------------
# 5-layer facial stack software compositor (for Mascots + Audit simulation)
# ---------------------------------------------------------------------------

def render_face_5stack(
    decomposed: dict[str, Any],
    *,
    blink: float = 0.0,
    smile_eyes: bool = False,
    gaze_x: float = 0.0,
    gaze_y: float = 0.0,
    mouth: str = "mouth_0",
    brow: str = "brow_normal",
    blush_alpha: float = 0.0,
    sparkle_alpha: float = 0.0,
    include_ahoge_ribbon: bool = True,
) -> np.ndarray:
    """Reference 5-layer facial renderer strictly honoring saber-knight-rig.json zOrder."""
    sprites = decomposed["sprites"]
    eye_geo = decomposed["eye_geometry"]

    canvas = np.zeros((1024, 1024, 4), dtype=np.uint8)
    # z=10: ribbon_tails renders BEHIND body_base so silver hair naturally overlaps the tucked ribbon root!
    if include_ahoge_ribbon:
        rb_img, (rx, ry, _, _) = sprites["ribbon_tails"]
        canvas = alpha_composite_over(canvas, rb_img, rx, ry)

    # z=20: Base body (L1 Clean Face embedded, static brows cleanly removed)
    body_img, (bx, by, _, _) = sprites["body_base"]
    canvas = alpha_composite_over(canvas, body_img, bx, by)

    # z=28: Optional cheek blush boost (sits right on L1 porcelain skin)
    if blush_alpha > 0.01:
        bl_img, (blx, bly, _, _) = sprites["blush_overlay"]
        bl_mod = bl_img.copy()
        bl_mod[..., 3] = np.clip(np.round(bl_mod[..., 3].astype(np.float32) * blush_alpha), 0, 255).astype(np.uint8)
        canvas = alpha_composite_over(canvas, bl_mod, blx, bly)

    # z=30-31: L2 + L3 + L4 Eyes
    if smile_eyes:
        for side in ("left", "right"):
            sm_img, (sx, sy, _, _) = sprites[f"eye_closed_smile_{side}"]
            canvas = alpha_composite_over(canvas, sm_img, sx, sy)
    elif blink >= 0.92:
        for side in ("left", "right"):
            cl_img, (cx, cy, _, _) = sprites[f"eye_closed_{side}"]
            canvas = alpha_composite_over(canvas, cl_img, cx, cy)
    else:
        for side in ("left", "right"):
            geo = eye_geo[side]
            ew_img, (ewx, ewy, eww, ewh) = sprites[f"eye_white_{side}"]
            ir_img, (irx, iry, irw, irh) = sprites[f"iris_{side}"]
            el_img, (elx, ely, elw, elh) = sprites[f"eyelid_{side}"]

            top_y = geo["eyelidTopY"]
            closed_y = geo["eyelidClosedY"]
            cut_y = top_y + (closed_y - top_y) * blink

            gx_px = int(round(gaze_x * geo["maxGazeOffset"][0]))
            gy_px = int(round(gaze_y * geo["maxGazeOffset"][1]))

            # Composite L2 sclera + L3 iris into sclera-sized local buffer
            eye_buf = ew_img.copy()
            ir_rel_x = (irx + gx_px) - ewx
            ir_rel_y = (iry + gy_px) - ewy
            eye_buf = alpha_composite_over(eye_buf, ir_img, ir_rel_x, ir_rel_y)
            if sparkle_alpha > 0.01:
                sp_img, _ = sprites["eye_sparkle"]
                sp_mod = sp_img.copy()
                sp_mod[..., 3] = np.clip(np.round(sp_mod[..., 3].astype(np.float32) * sparkle_alpha), 0, 255).astype(np.uint8)
                sp_rx = ir_rel_x + (irw - sp_img.shape[1]) // 2 + int(round(gx_px * 0.25))
                sp_ry = ir_rel_y + (irh - sp_img.shape[0]) // 2 + int(round(gy_px * 0.25))
                eye_buf = alpha_composite_over(eye_buf, sp_mod, sp_rx, sp_ry)

            # Curved blink clipping line matching the natural arched upper eyelid (zero corner peek, zero double iris!)
            yy_loc = np.arange(ewh, dtype=np.float32)[:, None] + float(ewy)
            xx_norm = np.linspace(-1.0, 1.0, eww, dtype=np.float32)[None, :]
            arch_curve = 3.5 * (xx_norm ** 2) * (1.0 - 0.55 * blink)
            blink_vis = (
                np.clip((yy_loc - (cut_y + 1.5 + arch_curve)) / 2.8, 0.0, 1.0)
                if blink > 0.01
                else np.ones((ewh, eww), dtype=np.float32)
            )
            sclera_a = ew_img[..., 3].astype(np.float32) / 255.0
            eye_buf[..., 3] = np.clip(np.round(sclera_a * blink_vis * 255.0), 0, 255).astype(np.uint8)
            canvas = alpha_composite_over(canvas, eye_buf, ewx, ewy)

            # L4 Upper eyelash: when open draw master eyelid; during mid-blink smoothly lower a
            # clean single-arch lash curve so the static upper crease never doubles up!
            if blink <= 0.01:
                canvas = alpha_composite_over(canvas, el_img, elx, ely)
            else:
                # Trim the faint upper eyelid crease line from the top 9px of el_img during mid-blink
                # so compressing the upper lash NEVER creates a double-eyelid ghost!
                el_clean = el_img.copy()
                trim_y = np.arange(elh, dtype=np.float32)[:, None]
                crease_fade = np.clip((trim_y - 8.0) / 5.0, 0.0, 1.0)
                el_clean[..., 3] = np.clip(np.round(el_clean[..., 3].astype(np.float32) * crease_fade), 0, 255).astype(np.uint8)
                scale_y = max(0.46, 1.0 - 0.50 * blink)
                new_h = max(10, int(round(elh * scale_y)))
                squashed = np.array(
                    Image.fromarray(el_clean, mode="RGBA").resize((elw, new_h), Image.Resampling.LANCZOS),
                    dtype=np.uint8,
                )
                shift_y = int(round((closed_y - top_y) * blink * 0.84))
                canvas = alpha_composite_over(canvas, squashed, elx, ely + shift_y)

    # z=34: L4 Mouth
    if mouth in sprites:
        m_img, (mx, my, _, _) = sprites[mouth]
        canvas = alpha_composite_over(canvas, m_img, mx, my)

    # z=40: L5 Front Bangs Overlay ALWAYS renders on top of L1-L4 eyes & mouth!
    fb_img, (fbx, fby, _, _) = sprites["front_bangs_overlay"]
    canvas = alpha_composite_over(canvas, fb_img, fbx, fby)

    # z=42: Translucent anime eyebrows (rendered delicately over bangs just like the original artwork!)
    if brow in sprites:
        br_img, (brx, bry, _, _) = sprites[brow]
        canvas = alpha_composite_over(canvas, br_img, brx, bry)

    # z=45: Top Ahoge cowlick
    if include_ahoge_ribbon:
        ah_img, (ax, ay, _, _) = sprites["ahoge"]
        canvas = alpha_composite_over(canvas, ah_img, ax, ay)

    return canvas


# ---------------------------------------------------------------------------
# Penguin master decomposition (wingless body + L/R wings + blink/smile + blush)
# ---------------------------------------------------------------------------

def decompose_penguin(peng_rgb: np.ndarray) -> dict[str, Any]:
    """Decompose 1024x1024 penguin master into articulated rig parts + clean companion cutout."""
    h, w, _ = peng_rgb.shape
    assert (w, h) == (1024, 1024), f"Expected 1024x1024 penguin master, got {(w, h)}"

    full_rgba = unmix_white_background(peng_rgb, white_tol=10, chroma_tol=8, band_width=3)
    rgb_f = peng_rgb.astype(np.float32)
    r_c, g_c, b_c = rgb_f[..., 0], rgb_f[..., 1], rgb_f[..., 2]
    xx_p = np.arange(w, dtype=np.float32)[None, :]
    yy_p = np.arange(h, dtype=np.float32)[:, None]

    # Exact wing contours traced from 2x grid_peng_wings.png (strictly BELOW the golden cape hem
    # and excluding outer brown/gold cape curl tips -> ZERO brown bumps on flipper edges!).
    wing_l_outer_poly = _poly_mask((h, w), [
        (268, 644), (344, 642), (332, 664), (311, 691), (284, 713),
        (252, 728), (228, 729), (222, 716), (230, 692), (247, 665),
    ])
    wing_r_outer_poly = _poly_mask((h, w), [
        (748, 644), (672, 642), (684, 664), (705, 691), (732, 713),
        (764, 728), (788, 729), (794, 716), (786, 692), (769, 665),
    ])

    # Warm gold/brown cape hem detector (strictly excluded from cool slate-blue flippers!)
    is_warm_hem = (((r_c - b_c) > 10.0) & (r_c > 82.0)) | ((yy_p < 658.0) & ((r_c - b_c) > 3.0))

    def _build_wing_sprite(outer_poly: np.ndarray, is_left: bool) -> tuple[np.ndarray, tuple[int, int, int, int]]:
        raw_m = outer_poly & (full_rgba[..., 3] > 2) & (~is_warm_hem)
        raw_m = _erode_bool(_dilate_bool(raw_m, 1), 1) & outer_poly & (full_rgba[..., 3] > 2) & (~is_warm_hem)

        w_rgba = np.zeros((h, w, 4), dtype=np.uint8)
        w_rgba[raw_m] = full_rgba[raw_m]

        # Build seamless 26px directional root Overbleed tucked behind the cape & shoulder:
        # Extrude the ACTUAL top pixel profile of the wing along the flipper's diagonal axis
        # with exact tangent-matched width so ZERO step or horizontal splice seam appears!
        ob_top_y = 616
        ref_y = 650
        slope = 0.56 if is_left else -0.56

        ref_band = w_rgba[ref_y - 2 : ref_y + 3].astype(np.float32)
        ref_alpha = ref_band[..., 3]
        ref_valid = ref_alpha > 180.0
        xs_ref = np.where(np.any(ref_valid, axis=0))[0]
        if len(xs_ref) >= 6:
            rx0, rx1 = int(xs_ref.min()), int(xs_ref.max())
            prof_rgb = np.zeros((w, 3), dtype=np.float32)
            for x in range(rx0, rx1 + 1):
                col_v = ref_valid[:, x]
                if np.any(col_v):
                    prof_rgb[x] = ref_band[col_v, x, :3].mean(axis=0)
                else:
                    prof_rgb[x] = np.array([76.0, 82.0, 102.0], dtype=np.float32)

            # Tangent-matched shoulder extrusion mask: width matches (rx0..rx1) at ref_y and smoothly
            # rounds off into a shoulder dome toward ob_top_y (zero side notch at y=644!)
            ob_fill_zone = np.zeros((h, w), dtype=np.bool_)
            ob_rgb = w_rgba[..., :3].astype(np.float32)
            half_w0 = 0.5 * (rx1 - rx0)
            cx0 = 0.5 * (rx0 + rx1)
            for y in range(ob_top_y, ref_y + 1):
                dy = float(ref_y - y)
                t = dy / max(float(ref_y - ob_top_y), 1.0)
                # Smooth dome width profile: 1.0 at base -> softly rounds to 0.35 at top dome
                dome_w = half_w0 * math.sqrt(max(0.10, 1.0 - 0.86 * (t ** 2.2)))
                cx_y = cx0 + dy * slope
                x_lo_f = cx_y - dome_w
                x_hi_f = cx_y + dome_w
                row_mask = (xx_p[0] >= x_lo_f) & (xx_p[0] <= x_hi_f) & (~raw_m[y])
                row_xs = np.where(row_mask)[0]
                if len(row_xs) == 0:
                    continue
                ob_fill_zone[y, row_xs] = True
                # Map row_xs linearly back onto (rx0..rx1) so left/right borders flow seamlessly!
                u = (row_xs.astype(np.float32) - x_lo_f) / max(x_hi_f - x_lo_f, 1.0)
                src_x = np.clip(rx0 + u * (rx1 - rx0), float(rx0), float(rx1))
                x_lo = np.floor(src_x).astype(np.int32)
                x_hi = np.minimum(x_lo + 1, rx1)
                frac = (src_x - x_lo)[..., None]
                sampled = prof_rgb[x_lo] * (1.0 - frac) + prof_rgb[x_hi] * frac
                shade = 1.0 - 0.12 * np.clip(t, 0.0, 1.0)
                ob_rgb[y, row_xs] = sampled * shade

            w_rgba[..., :3] = np.clip(np.round(ob_rgb), 0, 255).astype(np.uint8)
            seam_mask = _dilate_bool(ob_fill_zone, 3) & (yy_p >= 638.0) & (yy_p <= 654.0) & (raw_m | ob_fill_zone)
            if np.any(seam_mask):
                blurred_seam = _gaussian_blur_f32(w_rgba[..., :3].astype(np.float32), 1.35)
                w_rgba[seam_mask, :3] = np.clip(np.round(blurred_seam[seam_mask]), 0, 255).astype(np.uint8)

            ob_fade = np.broadcast_to(np.clip((yy_p - 616.0) / 10.0, 0.0, 1.0), (h, w))
            w_rgba[ob_fill_zone, 3] = np.clip(np.round(ob_fade[ob_fill_zone] * 255.0), 0, 255).astype(np.uint8)
            all_m = raw_m | ob_fill_zone
        else:
            all_m = raw_m

        # Clean smooth anti-aliased boundary preserving exact unmixed outer alpha on the original wing
        soft = _gaussian_blur_f32(all_m.astype(np.float32), 0.65)
        w_rgba[..., 3] = np.minimum(
            np.where(raw_m, full_rgba[..., 3], w_rgba[..., 3]),
            np.clip(np.round(soft * 255.0), 0, 255).astype(np.uint8),
        )
        return tight_crop_rgba(w_rgba, pad=4)

    wing_l, wing_l_rect = _build_wing_sprite(wing_l_outer_poly, is_left=True)
    wing_r, wing_r_rect = _build_wing_sprite(wing_r_outer_poly, is_left=False)

    # Build wingless penguin_body:
    # 1. Preserve 100% of the starlight cape & its golden wave hem (including outer golden curls!).
    # 2. Cleanly strip protruding flippers AND lower back-cape triangles below the main cape hem.
    # 3. Reconstruct smooth rounded slate-navy torso flanks under the cape via harmonic inpainting
    #    (ZERO flat solid-gray rectangles, ZERO sharp armpit notches!).
    body_rgba = full_rgba.copy()

    # Smooth curved torso silhouette following the penguin's true oval body line from cape hem down to feet
    torso_pts_l = [(333, 636), (324, 658), (317, 686), (313, 718), (313, 754), (322, 792)]
    torso_pts_r = [(683, 636), (692, 658), (699, 686), (703, 718), (703, 754), (694, 792)]
    torso_smooth_l = [(x, y) for x, y, _ in _sample_catmull_rom_stroke([(x, y, 1.0) for x, y in torso_pts_l], 12)]
    torso_smooth_r = [(x, y) for x, y, _ in _sample_catmull_rom_stroke([(x, y, 1.0) for x, y in torso_pts_r], 12)]
    torso_poly = torso_smooth_l + [(508, 880)] + list(reversed(torso_smooth_r))
    torso_keep = _poly_mask((h, w), torso_poly)

    # Protect the ENTIRE main upper cape & golden hem (smoothly tracing its true lower gold contour!)
    main_cape_protect = _poly_mask((h, w), [
        (240, 560), (776, 560), (776, 658), (766, 658), (750, 646),
        (710, 642), (656, 640), (508, 676), (360, 640), (306, 642),
        (266, 646), (250, 658), (240, 658),
    ])

    lower_wing_clear_l = _poly_mask((h, w), [(200, 638), (336, 638), (318, 750), (200, 750)])
    lower_wing_clear_r = _poly_mask((h, w), [(820, 638), (680, 638), (698, 750), (820, 750)])
    clear_outside = (wing_l_outer_poly | wing_r_outer_poly | lower_wing_clear_l | lower_wing_clear_r) & (~torso_keep) & (~main_cape_protect)

    # Anti-aliased erase of outer flippers & back-cape tips
    clear_soft = _gaussian_blur_f32(clear_outside.astype(np.float32), 0.70)
    body_rgba[..., 3] = np.clip(
        np.round(body_rgba[..., 3].astype(np.float32) * (1.0 - np.clip(clear_soft * 1.15, 0.0, 1.0))),
        0,
        255,
    ).astype(np.uint8)

    # Harmonically repair ONLY the narrow pale-silver inner-flipper sliver inside torso_keep
    # using real neighboring cool slate-navy penguin body shading (zero flat rectangle patches!).
    flank_zone_l = torso_keep & (xx_p <= 346.0) & (yy_p >= 638.0) & (yy_p <= 724.0) & (~main_cape_protect)
    flank_zone_r = torso_keep & (xx_p >= 670.0) & (yy_p >= 638.0) & (yy_p <= 724.0) & (~main_cape_protect)
    lum_p = 0.299 * r_c + 0.587 * g_c + 0.114 * b_c
    # Only pixels inside the narrow flank zone that are bright pale flipper rim (>128) or stray warm gold
    flank_repair = (flank_zone_l | flank_zone_r) & ((lum_p > 120.0) | ((r_c - b_c) > 8.0)) & (body_rgba[..., 3] > 20)
    flank_repair = _dilate_4(flank_repair, 1) & (flank_zone_l | flank_zone_r) & (body_rgba[..., 3] > 20)
    # Trusted dark slate-navy torso pixels just inward/below the repaired sliver
    slate_body_valid = (
        torso_keep
        & (yy_p >= 640.0)
        & (yy_p <= 780.0)
        & (lum_p >= 48.0)
        & (lum_p <= 112.0)
        & ((b_c - r_c) >= 6.0)
        & (~flank_repair)
        & (body_rgba[..., 3] > 220)
    )
    if np.any(flank_repair):
        body_rgba[..., :3] = harmonic_inpaint(
            body_rgba[..., :3],
            flank_repair,
            boundary_valid=slate_body_valid,
            iters=240,
            feather_to_valid_only=True,
        )
        # Apply gentle 2.2px dark charcoal outer contour strictly along the freshly exposed torso silhouette
        exposed_edge = (flank_zone_l | flank_zone_r) & (body_rgba[..., 3] > 40) & _dilate_bool(body_rgba[..., 3] < 40, 2)
        outline_col = np.array([44.0, 46.0, 66.0], dtype=np.float32)
        cur_f = body_rgba[..., :3].astype(np.float32)
        edge_a = _gaussian_blur_f32(exposed_edge.astype(np.float32), 0.7)
        cur_f = cur_f * (1.0 - edge_a[..., None] * 0.85) + outline_col * (edge_a[..., None] * 0.85)
        body_rgba[..., :3] = np.clip(np.round(cur_f), 0, 255).astype(np.uint8)

    body_rgba = edge_pad_rgba(body_rgba, iters=4)
    body_crop, body_rect = tight_crop_rgba(body_rgba, pad=5)

    # Penguin closed / happy smile eyes patch:
    # 1. Sample true penguin creamy-white face shading via harmonic inpaint over the open eyes
    #    so the eye cover blends invisibly into the face (ZERO harsh circular white sticker edge!).
    # 2. Draw silky C1 Catmull-Rom crescent smile & soft sleep arcs with delicate tapered tips!
    pe_x0, pe_y0, pe_w, pe_h = 372, 392, 274, 86
    eye_patch_rgb = peng_rgb[pe_y0 : pe_y0 + pe_h, pe_x0 : pe_x0 + pe_w]
    yy_pe, xx_pe = np.mgrid[0:pe_h, 0:pe_w].astype(np.float32)
    lcx, lcy = 418.0 - pe_x0, 434.0 - pe_y0
    rcx, rcy = 600.0 - pe_x0, 434.0 - pe_y0
    eye_erase_pe = (np.hypot(xx_pe - lcx, yy_pe - lcy) <= 27.5) | (np.hypot(xx_pe - rcx, yy_pe - rcy) <= 27.5)
    face_white_valid = (
        (eye_patch_rgb[..., 0] >= 235)
        & (eye_patch_rgb[..., 1] >= 232)
        & (eye_patch_rgb[..., 2] >= 235)
        & (~eye_erase_pe)
    )
    clean_peng_face = harmonic_inpaint(eye_patch_rgb, eye_erase_pe, boundary_valid=face_white_valid, iters=220)
    disc_l = np.clip((33.5 - np.hypot(xx_pe - lcx, yy_pe - lcy)) / 6.5, 0.0, 1.0)
    disc_r = np.clip((33.5 - np.hypot(xx_pe - rcx, yy_pe - rcy)) / 6.5, 0.0, 1.0)
    cover_a = np.maximum(disc_l, disc_r)

    def _make_peng_eye_overlay(mode: str) -> np.ndarray:
        base = np.zeros((pe_h, pe_w, 4), dtype=np.uint8)
        base[..., :3] = clean_peng_face
        base[..., 3] = np.clip(np.round(cover_a * 255.0), 0, 255).astype(np.uint8)

        ss = 4
        arc_im = Image.new("RGBA", (pe_w * ss, pe_h * ss), (0, 0, 0, 0))
        d = ImageDraw.Draw(arc_im)
        col = (46, 48, 68, 255)
        for cx in (lcx, rcx):
            cy = lcy
            if mode == "smile":
                ctrl = [
                    (cx - 21.0, cy + 5.0, 1.6),
                    (cx - 12.0, cy - 6.5, 3.3),
                    (cx, cy - 11.0, 3.8),
                    (cx + 12.0, cy - 6.5, 3.3),
                    (cx + 21.0, cy + 5.0, 1.6),
                ]
            else:
                ctrl = [
                    (cx - 21.0, cy - 2.5, 1.5),
                    (cx - 11.5, cy + 5.5, 3.1),
                    (cx, cy + 8.5, 3.5),
                    (cx + 11.5, cy + 5.5, 3.1),
                    (cx + 21.0, cy - 2.5, 1.5),
                ]
            dense = _sample_catmull_rom_stroke(ctrl, samples_per_seg=32)
            for px, py, pr in dense:
                d.ellipse(((px - pr) * ss, (py - pr) * ss, (px + pr) * ss, (py + pr) * ss), fill=col)
        arcs = np.array(arc_im.resize((pe_w, pe_h), Image.Resampling.LANCZOS), dtype=np.uint8)
        return edge_pad_rgba(alpha_composite_over(base, arcs, 0, 0), iters=2)

    peng_eyes_smile = _make_peng_eye_overlay("smile")
    peng_eyes_blink = _make_peng_eye_overlay("blink")

    # Penguin blush overlay (boosts pink cheeks at (378, 474) and (638, 474))
    pb_x0, pb_y0, pb_w, pb_h = 330, 446, 356, 62
    yy, xx = np.mgrid[0:pb_h, 0:pb_w].astype(np.float32)
    gl = np.exp(-(((xx - (378 - pb_x0)) / 34.0) ** 2 + ((yy - (476 - pb_y0)) / 20.0) ** 2)) * 0.62
    gr = np.exp(-(((xx - (638 - pb_x0)) / 34.0) ** 2 + ((yy - (476 - pb_y0)) / 20.0) ** 2)) * 0.62
    peng_blush = np.zeros((pb_h, pb_w, 4), dtype=np.uint8)
    peng_blush[..., 0] = 250
    peng_blush[..., 1] = 136
    peng_blush[..., 2] = 148
    peng_blush[..., 3] = np.clip(np.round((gl + gr) * 255.0), 0, 255).astype(np.uint8)

    # Clean standalone transparent companion icon (256x256)
    full_tight, _ = tight_crop_rgba(full_rgba, pad=10)
    fh, fw = full_tight.shape[:2]
    side = max(fw, fh)
    sq = np.zeros((side, side, 4), dtype=np.uint8)
    sq = alpha_composite_over(sq, full_tight, (side - fw) // 2, (side - fh) // 2)
    companion_256 = np.array(
        Image.fromarray(sq, mode="RGBA").resize((256, 256), Image.Resampling.LANCZOS),
        dtype=np.uint8,
    )
    companion_256 = edge_pad_rgba(companion_256, iters=2)

    return {
        "full_rgba": full_rgba,
        "companion_256": companion_256,
        "sprites": {
            "penguin_body": (body_crop, body_rect),
            "penguin_wing_left": (wing_l, wing_l_rect),
            "penguin_wing_right": (wing_r, wing_r_rect),
            "penguin_eyes_smile": (peng_eyes_smile, (pe_x0, pe_y0, pe_w, pe_h)),
            "penguin_eyes_blink": (peng_eyes_blink, (pe_x0, pe_y0, pe_w, pe_h)),
            "penguin_blush_overlay": (peng_blush, (pb_x0, pb_y0, pb_w, pb_h)),
        },
        "pivots": {
            "left_wing": [336.0, 642.0],
            "right_wing": [680.0, 642.0],
            "body_center": [508.0, 620.0],
            "foot_base_y": 864.0,
        },
    }


# ---------------------------------------------------------------------------
# Unified 9-Pose Head-Height & Ground-Line Anatomical Calibration
# ---------------------------------------------------------------------------
# All 9 poses (idle + 4 poses + 4 actions) are normalized strictly by Saber's true skull height
# (crown hairline excluding ahoge -> chin bottom) to TARGET_HEAD_H = 322.0 px (idle master truth)
# so switching between ANY two poses keeps head visual diameter within <= +/-2% (0 size jump!).
# All 8 grounded poses lock onto the same horizontal ground line; leap is elevated airborne.

TARGET_HEAD_H_PX = 322.0
GROUND_LINE_Y_PX = 952.0
SLEEP_GROUND_LINE_Y_PX = 950.5

# Coordinates below are in each pose's raw tight-cropped space (pad=2) measured from 2x/4x grids.
# Note: tight_crop with pad=2 shifts old pad=6 coordinates by (-4, -4) unless clamped at border 0.
# We measure and convert from each sheet's master coordinates dynamically so crop padding never drifts!
POSE_ANATOMY_MASTER: dict[str, dict[str, Any]] = {
    "idle": {
        "head_top": (508.0, 123.0),
        "chin": (512.0, 445.0),
        "ground_y": 952.0,
        "center_x": 508.0,
        "airborne": False,
        "foot_lock_uv_y": 0.85,
    },
    # 1248x832 poses master coordinates (measured on 2x/4x verified grids)
    "wave": {
        "head_top": (374.0, 54.0),
        "chin": (379.0, 198.0),
        "ground_y": 414.0,
        "center_x": 372.0,
        "airborne": False,
        "foot_lock_uv_y": 0.78,
    },
    "read": {
        "head_top": (855.0, 80.0),
        "chin": (868.0, 229.0),
        "ground_y": 406.0,
        "center_x": 869.0,
        "airborne": False,
        "foot_lock_uv_y": 0.74,
    },
    "sword": {
        "head_top": (380.0, 451.0),
        "chin": (386.0, 597.0),
        "ground_y": 808.0,
        "center_x": 392.0,
        "airborne": False,
        "foot_lock_uv_y": 0.78,
    },
    "sleep": {
        "head_top": (793.0, 574.0),
        "chin": (837.0, 731.0),
        "ground_y": 770.0,
        "center_x": 885.0,
        "airborne": False,
        "foot_lock_uv_y": 0.74,
    },
    # 1248x832 extra actions master coordinates (measured on 2x/4x verified grids)
    "leap": {
        "head_top": (370.0, 56.0),
        "chin": (376.0, 197.0),
        "ground_y": 418.0,
        "center_x": 370.0,
        "airborne": True,
        "airborne_lift_px": 40.0,
        "foot_lock_uv_y": 1.0,
    },
    "command": {
        "head_top": (868.0, 60.0),
        "chin": (870.0, 202.0),
        "ground_y": 417.0,
        "center_x": 872.0,
        "airborne": False,
        "foot_lock_uv_y": 0.78,
    },
    "note": {
        "head_top": (375.0, 454.0),
        "chin": (377.0, 598.0),
        "ground_y": 811.0,
        "center_x": 381.0,
        "airborne": False,
        "foot_lock_uv_y": 0.78,
    },
    "guard": {
        "head_top": (870.0, 455.0),
        "chin": (868.0, 600.0),
        "ground_y": 811.0,
        "center_x": 880.0,
        "airborne": False,
        "foot_lock_uv_y": 0.78,
    },
}


def compute_pose_calibration(
    name: str,
    src_rect_master: tuple[int, int, int, int],
) -> dict[str, Any]:
    """Compute exact 1:1 unified stageScale, anchor & stageOffset from master-space anatomy."""
    anat = POSE_ANATOMY_MASTER[name]
    rx, ry, rw, rh = src_rect_master
    ht_local = (anat["head_top"][0] - rx, anat["head_top"][1] - ry)
    ch_local = (anat["chin"][0] - rx, anat["chin"][1] - ry)
    ground_local = anat["ground_y"] - ry
    cx_local = anat["center_x"] - rx

    head_h_px = math.hypot(ch_local[0] - ht_local[0], ch_local[1] - ht_local[1])
    stage_scale = TARGET_HEAD_H_PX / max(head_h_px, 1.0)

    anchor_x = round(cx_local / max(rw, 1), 5)
    anchor_y = round(ground_local / max(rh, 1), 5)

    foot_base = 948.0  # spec.coordinateSpace.footBaseY
    if anat.get("airborne"):
        target_ground = GROUND_LINE_Y_PX - float(anat.get("airborne_lift_px", 40.0))
    elif name == "sleep":
        target_ground = SLEEP_GROUND_LINE_Y_PX
    else:
        target_ground = GROUND_LINE_Y_PX

    offset_y = round(target_ground - foot_base, 2)
    return {
        "anchor": [anchor_x, anchor_y],
        "stageScale": round(stage_scale, 5),
        "stageOffset": [0.0, offset_y],
        "metrics": {
            "headTopLocal": [round(ht_local[0], 2), round(ht_local[1], 2)],
            "chinLocal": [round(ch_local[0], 2), round(ch_local[1], 2)],
            "chinUvY": round(ch_local[1] / max(rh, 1), 4),
            "headH_px": round(head_h_px, 3),
            "scaledHeadH": round(head_h_px * stage_scale, 2),
            "groundYLocal": round(ground_local, 2),
            "centerXLocal": round(cx_local, 2),
            "targetGroundY": round(target_ground, 2),
            "footLockUvY": float(anat.get("foot_lock_uv_y", 0.78)),
            "airborne": bool(anat.get("airborne", False)),
        },
    }


def _extract_articulated_limb(
    pose_rgba: np.ndarray,
    limb_poly: list[tuple[float, float]],
    *,
    erase_poly: list[tuple[float, float]] | None = None,
    protect_mask: np.ndarray | None = None,
    overbleed_mask: np.ndarray | None = None,
    overbleed_valid: np.ndarray | None = None,
    inpaint_regions: list[tuple[np.ndarray, np.ndarray]] | None = None,
    soft_root_mask: np.ndarray | None = None,
    limb_pad: int = 3,
) -> tuple[np.ndarray, np.ndarray, tuple[int, int, int, int]]:
    """Split an articulated limb/prop cleanly from a pose sprite with harmonic body repair & root overbleed."""
    h, w, _ = pose_rgba.shape
    alpha_pos = pose_rgba[..., 3] > 2
    l_poly = _poly_mask((h, w), limb_poly)
    limb_core = l_poly & alpha_pos
    if protect_mask is not None:
        limb_core = limb_core & (~protect_mask)

    # 1. Build articulated limb RGBA (with optional shoulder/root overbleed for 0-gap rotation)
    limb_full = np.zeros((h, w, 4), dtype=np.uint8)
    limb_full[limb_core] = pose_rgba[limb_core]

    if overbleed_mask is not None and np.any(overbleed_mask):
        ob_new = overbleed_mask & (~limb_core)
        if np.any(ob_new):
            ob_rgb = pose_rgba[..., :3].copy()
            valid = overbleed_valid if overbleed_valid is not None else limb_core
            ob_rgb = harmonic_inpaint(ob_rgb, ob_new, boundary_valid=valid, iters=200, feather_to_valid_only=True)
            ob_soft = _gaussian_blur_f32((limb_core | ob_new).astype(np.float32), 0.75)
            limb_full[..., :3] = np.where(ob_new[..., None], ob_rgb, limb_full[..., :3])
            limb_full[..., 3] = np.where(
                ob_new,
                np.clip(np.round(ob_soft * 255.0), 0, 255).astype(np.uint8),
                limb_full[..., 3],
            )

    if soft_root_mask is not None:
        limb_full[..., 3] = np.clip(
            np.round(limb_full[..., 3].astype(np.float32) * np.clip(soft_root_mask, 0.0, 1.0)),
            0,
            255,
        ).astype(np.uint8)

    limb_crop, limb_local_rect = tight_crop_rgba(limb_full, pad=limb_pad, alpha_thresh=4)

    # 2. Build clean repaired body RGBA (erase protruding limb + harmonically heal overlapped garment/hair)
    body_rgba = pose_rgba.copy()
    e_poly = _poly_mask((h, w), erase_poly) if erase_poly is not None else l_poly
    erase_mask = e_poly & alpha_pos
    if protect_mask is not None:
        erase_mask = erase_mask & (~protect_mask)

    inpaint_union = np.zeros((h, w), dtype=np.bool_)
    if inpaint_regions:
        for reg_mask, _ in inpaint_regions:
            inpaint_union |= reg_mask

    clear_to_bg = erase_mask & (~inpaint_union)
    clear_soft = _gaussian_blur_f32(clear_to_bg.astype(np.float32), 0.55)
    body_rgba[..., 3] = np.clip(
        np.round(body_rgba[..., 3].astype(np.float32) * (1.0 - np.clip(clear_soft * 1.18, 0.0, 1.0))),
        0,
        255,
    ).astype(np.uint8)

    if inpaint_regions:
        for reg_mask, reg_valid in inpaint_regions:
            if not np.any(reg_mask):
                continue
            body_rgba[..., :3] = harmonic_inpaint(
                body_rgba[..., :3],
                reg_mask,
                boundary_valid=reg_valid & (~reg_mask) & (body_rgba[..., 3] > 180),
                iters=280,
                feather_to_valid_only=True,
            )
            # Only restore opaque alpha strictly inside the healed region (with 0.5px anti-aliased edge)
            reg_alpha = np.clip(
                np.round(_gaussian_blur_f32(reg_mask.astype(np.float32), 0.45) * 255.0 * 1.15),
                0,
                255,
            ).astype(np.uint8)
            body_rgba[..., 3] = np.where(reg_mask, np.maximum(body_rgba[..., 3], 255), np.maximum(body_rgba[..., 3], np.where(clear_to_bg, 0, reg_alpha)))

    body_rgba = edge_pad_rgba(body_rgba, iters=3)
    return body_rgba, limb_crop, limb_local_rect


def _build_read_eyes_closed_patch(read_rgba: np.ndarray) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """Build seamless skin-matched closed-eye blink overlay for seated 'read' pose.

    Coordinates are in raw read crop (pad=2, shifted -4 vs pad=6 grid).
    """
    h, w, _ = read_rgba.shape
    # Detect shift dynamically from crop size (pad=2 => w=374, h=351 vs pad=6 => 382x359, dx=-4, dy=-4)
    dx = (w - 382) // 2
    dy = (h - 359) // 2
    s = lambda x, y: (x + dx, y + dy)

    rgb = read_rgba[..., :3]
    rgb_f = rgb.astype(np.float32)
    r_c, g_c, b_c = rgb_f[..., 0], rgb_f[..., 1], rgb_f[..., 2]
    lum = 0.299 * r_c + 0.587 * g_c + 0.114 * b_c

    # Exact eye socket masks measured on 4x zoom_read_eyes.png (with +3px lower coverage so 0 lower-iris peek!)
    eye_l = _poly_mask((h, w), [
        s(137, 141), s(144, 132), s(156, 129), s(170, 132),
        s(174, 143), s(171, 154), s(156, 155), s(142, 152),
    ])
    eye_r = _poly_mask((h, w), [
        s(193, 128), s(203, 116), s(218, 112), s(231, 118),
        s(230, 135), s(222, 143), s(205, 144), s(195, 139),
    ])
    eye_erase = eye_l | eye_r

    # Protect cool silver bangs strictly above & between eyes
    is_bang_hair = (b_c >= r_c - 2.0) & (lum > 165.0) & (~_ellipse_mask((h, w), *s(158, 142), 11, 8)) & (~_ellipse_mask((h, w), *s(212, 128), 12, 9))
    eye_erase = eye_erase & (~is_bang_hair)
    # Expand inpaint domain wider than the cover alpha so feathered rim samples 100% pure peach skin
    eye_inpaint = _dilate_4(eye_erase, 4) & (~is_bang_hair) & (read_rgba[..., 3] > 200)

    # Pure warm peach skin boundary
    skin_valid = (
        (r_c >= 218.0) & (g_c >= 186.0) & (b_c >= 178.0)
        & ((r_c - b_c) >= 4.0) & (~eye_inpaint) & (read_rgba[..., 3] > 220)
    )
    clean_face = harmonic_inpaint(rgb, eye_inpaint, boundary_valid=skin_valid, iters=340, feather_to_valid_only=True)

    # Smooth feather mask strictly inside eye_inpaint with clean noise cutoff (0 dark/white halo speckles!)
    cover_m = _gaussian_blur_f32(_dilate_4(eye_erase, 1).astype(np.float32), 1.0)
    cover_m = np.where(is_bang_hair, 0.0, np.clip((cover_m - 0.08) / 0.78, 0.0, 1.0))

    x0, y0 = max(0, int(130 + dx)), max(0, int(106 + dy))
    x1, y1 = min(w, int(238 + dx)), min(h, int(160 + dy))
    pw, ph = x1 - x0, y1 - y0

    patch = np.zeros((ph, pw, 4), dtype=np.uint8)
    patch[..., :3] = clean_face[y0:y1, x0:x1]
    patch[..., 3] = np.clip(np.round(cover_m[y0:y1, x0:x1] * 255.0), 0, 255).astype(np.uint8)

    # Draw silky 4x supersampled C1 Catmull-Rom closed eyelashes matching Saber's plum-crimson ink
    def _loc(x: float, y: float, r: float) -> tuple[float, float, float]:
        return (x + dx - x0, y + dy - y0, r)

    lash_l = _draw_aa_tapered_lash_arc(
        pw, ph,
        [_loc(140, 140.5, 0.55), _loc(148, 144.2, 1.35), _loc(158.5, 145.0, 1.55), _loc(167.5, 142.0, 1.10), _loc(171.5, 139.5, 0.50)],
        outer_tint_side="left",
        flick_pts=[_loc(146, 143.5, 1.0), _loc(141, 142.2, 0.7), _loc(137.5, 139.8, 0.38)],
        crease_pts=[(148 + dx - x0, 135.5 + dy - y0), (158 + dx - x0, 134.5 + dy - y0), (166 + dx - x0, 136.0 + dy - y0)],
    )
    lash_r = _draw_aa_tapered_lash_arc(
        pw, ph,
        [_loc(196, 130.5, 0.50), _loc(203, 132.5, 1.10), _loc(213.5, 132.5, 1.55), _loc(223.5, 128.5, 1.35), _loc(229.0, 123.5, 0.55)],
        outer_tint_side="right",
        flick_pts=[_loc(223, 128.5, 1.0), _loc(228, 125.5, 0.7), _loc(231.5, 122.0, 0.38)],
        crease_pts=[(203 + dx - x0, 122.5 + dy - y0), (213 + dx - x0, 120.5 + dy - y0), (222 + dx - x0, 121.5 + dy - y0)],
    )
    patch = alpha_composite_over(patch, lash_l, 0, 0)
    patch = alpha_composite_over(patch, lash_r, 0, 0)
    return edge_pad_rgba(patch, iters=2), (x0, y0, pw, ph)


# ---------------------------------------------------------------------------
# 4-Pose master decomposition (wave / read / sword / sleep) + Articulated Parts
# ---------------------------------------------------------------------------

def decompose_poses(poses_rgb: np.ndarray) -> dict[str, Any]:
    """Decompose 1248x832 2x2 pose sheet into 4 clean poses + articulated parts (wave_arm, sword_arm, read_eyes_closed)."""
    h, w, _ = poses_rgb.shape
    assert (w, h) == (1248, 832), f"Expected 1248x832 poses master, got {(w, h)}"

    full_rgba = unmix_white_background(
        poses_rgb,
        extra_bg_seeds=POSES_EXTRA_BG_SEEDS,
        white_tol=10,
        chroma_tol=8,
        band_width=3,
    )

    quads = {
        "wave": (120, 12, 580, 424),
        "read": (630, 24, 1120, 428),
        "sword": (140, 424, 610, 830),
        "sleep": (640, 480, 1140, 824),
    }
    raw_poses: dict[str, tuple[np.ndarray, tuple[int, int, int, int]]] = {}
    for name, (x0, y0, x1, y1) in quads.items():
        sub = full_rgba[y0:y1, x0:x1]
        crop, rel_rect = tight_crop_rgba(sub, pad=2, alpha_thresh=4)
        raw_poses[name] = (crop, (x0 + rel_rect[0], y0 + rel_rect[1], rel_rect[2], rel_rect[3]))

    pose_bodies: dict[str, tuple[np.ndarray, tuple[int, int, int, int]]] = {}
    pose_parts: dict[str, list[dict[str, Any]]] = {"wave": [], "read": [], "sword": [], "sleep": []}
    part_sprites: dict[str, np.ndarray] = {}

    # 1. WAVE: extract right waving arm (fingers + black fingerless glove + gold-trimmed white sleeve)
    wave_raw, wave_rect = raw_poses["wave"]
    wh, ww = wave_raw.shape[:2]
    wdx, wdy = (ww - 359) // 2, (wh - 396) // 2
    ws = lambda x, y: (x + wdx, y + wdy)
    w_rgb = wave_raw[..., :3].astype(np.float32)
    w_r, w_g, w_b = w_rgb[..., 0], w_rgb[..., 1], w_rgb[..., 2]
    w_lum = 0.299 * w_r + 0.587 * w_g + 0.114 * w_b
    w_yy, w_xx = np.mgrid[0:wh, 0:ww].astype(np.float32)

    # Protect cool silver hair strands overlapping just above the glove & upper sleeve edge
    wave_hair_zone = _poly_mask((wh, ww), [
        ws(78, 96), ws(168, 96), ws(168, 168), ws(146, 158),
        ws(116, 134), ws(96, 126), ws(86, 122), ws(78, 118),
    ])
    wave_hair_protect = wave_hair_zone & (w_lum > 152.0) & ((w_b - w_r) >= -2.0)

    wave_arm_poly = [
        ws(32, 104), ws(60, 104), ws(78, 120), ws(92, 121), ws(106, 130),
        ws(126, 139), ws(146, 152), ws(162, 166), ws(168, 184), ws(162, 200),
        ws(144, 206), ws(114, 211), ws(90, 208), ws(72, 188), ws(66, 160),
        ws(46, 160), ws(32, 146),
    ]
    # Soft circular fade strictly on the inner shoulder edge (x > 146) so rotating sleeve blends smoothly into white shoulder
    w_dist_sh = np.hypot((w_xx - (152 + wdx)) / 18.0, (w_yy - (178 + wdy)) / 24.0)
    w_inner_side = w_xx > (148 + wdx)
    w_soft_root = np.where(w_inner_side, np.clip((1.08 - w_dist_sh) / 0.42, 0.0, 1.0), 1.0)

    # Heal ONLY the narrow cape inner corner strictly inside the natural navy cape silhouette behind lower sleeve hem
    wave_cape_heal = _poly_mask((wh, ww), [
        ws(138, 210), ws(158, 200), ws(160, 218), ws(132, 218),
    ]) & (wave_raw[..., 3] > 20)
    wave_navy_valid = (w_lum < 120.0) & ((w_b - w_r) > 10.0) & (w_yy >= 198 + wdy) & (w_xx >= 115 + wdx) & (w_xx <= 178 + wdx)

    wave_body, wave_arm_crop, wave_arm_local = _extract_articulated_limb(
        wave_raw,
        wave_arm_poly,
        erase_poly=[
            ws(30, 102), ws(64, 102), ws(86, 120), ws(105, 130), ws(128, 142),
            ws(150, 158), ws(154, 188), ws(150, 206), ws(134, 212), ws(108, 212),
            ws(70, 208), ws(62, 162), ws(30, 162),
        ],
        protect_mask=wave_hair_protect,
        inpaint_regions=[(wave_cape_heal, wave_navy_valid)],
        soft_root_mask=w_soft_root,
        limb_pad=3,
    )
    pose_bodies["wave"] = (wave_body, wave_rect)
    part_sprites["wave_arm"] = wave_arm_crop
    pose_parts["wave"].append({
        "id": "wave_arm",
        "role": "wave_arm",
        "atlas": "knight_poses",
        "localDst": {"x": wave_arm_local[0], "y": wave_arm_local[1], "w": wave_arm_local[2], "h": wave_arm_local[3]},
        "pivotLocal": [round(150.0 + wdx, 2), round(178.0 + wdy, 2)],
        "zOrder": 10,
    })

    # 2. SWORD: extract entire Avalon Starlight Sword + gloved right hand + right forearm
    sword_raw, sword_rect = raw_poses["sword"]
    sh, sw = sword_raw.shape[:2]
    sdx, sdy = (sw - 386) // 2, (sh - 390) // 2
    ss = lambda x, y: (x + sdx, y + sdy)
    s_rgb = sword_raw[..., :3].astype(np.float32)
    s_r, s_g, s_b = s_rgb[..., 0], s_rgb[..., 1], s_rgb[..., 2]
    s_lum = 0.299 * s_r + 0.587 * s_g + 0.114 * s_b
    s_yy, s_xx = np.mgrid[0:sh, 0:sw].astype(np.float32)

    # Protect floating silver hair curls just above the blade/crossguard (strictly keeping gold guard & sapphire gem on sword!)
    sword_hair_zone = _poly_mask((sh, sw), [
        ss(92, 108), ss(158, 108), ss(158, 178), ss(136, 174),
        ss(126, 158), ss(104, 144), ss(92, 134),
    ])
    sword_is_gold_or_gem = ((s_r - s_b) > 12.0) | ((s_b - s_r) > 26.0)
    sword_hair_protect = sword_hair_zone & (~sword_is_gold_or_gem) & (s_lum > 148.0)

    sword_arm_poly = [
        ss(4, 56), ss(24, 62), ss(64, 104), ss(108, 148), ss(124, 161),
        ss(139, 156), ss(131, 178), ss(150, 183), ss(174, 184), ss(188, 188),
        ss(188, 206), ss(172, 211), ss(156, 211), ss(162, 226), ss(154, 232),
        ss(136, 218), ss(120, 210), ss(108, 205), ss(86, 202), ss(88, 182),
        ss(74, 152), ss(42, 118), ss(10, 84),
    ]
    s_dist_sh = np.hypot((s_xx - (176 + sdx)) / 14.0, (s_yy - (196 + sdy)) / 16.0)
    s_inner_side = s_xx > (172 + sdx)
    s_soft_root = np.where(s_inner_side, np.clip((1.08 - s_dist_sh) / 0.45, 0.0, 1.0), 1.0)

    # Heal ONLY the narrow diagonal cape strip tucked strictly inside the true navy cape boundary behind sword pommel!
    # Preserves intact left white cape lapel (x < 134, y >= 210) and leaves open air (y < 208) 100% transparent!
    sword_cape_heal = _poly_mask((sh, sw), [
        ss(136, 212), ss(154, 208), ss(164, 210), ss(162, 229), ss(148, 230), ss(136, 220),
    ]) & (sword_raw[..., 3] > 20)
    sword_cape_valid = (
        (s_lum < 155.0) & ((s_b - s_r) > 12.0)
        & (s_yy >= 208 + sdy) & (s_yy <= 254 + sdy)
        & (s_xx >= 92 + sdx) & (s_xx <= 185 + sdx)
    )

    sword_body, sword_arm_crop, sword_arm_local = _extract_articulated_limb(
        sword_raw,
        sword_arm_poly,
        erase_poly=[
            ss(2, 54), ss(30, 62), ss(112, 148), ss(140, 154), ss(132, 180),
            ss(174, 184), ss(176, 206), ss(164, 212), ss(162, 230), ss(148, 230),
            ss(134, 216), ss(122, 208), ss(84, 202), ss(40, 122), ss(2, 86),
        ],
        protect_mask=sword_hair_protect,
        inpaint_regions=[(sword_cape_heal, sword_cape_valid)],
        soft_root_mask=s_soft_root,
        limb_pad=3,
    )
    pose_bodies["sword"] = (sword_body, sword_rect)
    part_sprites["sword_arm"] = sword_arm_crop
    pose_parts["sword"].append({
        "id": "sword_arm",
        "role": "sword_arm",
        "atlas": "knight_poses",
        "localDst": {"x": sword_arm_local[0], "y": sword_arm_local[1], "w": sword_arm_local[2], "h": sword_arm_local[3]},
        "pivotLocal": [round(176.0 + sdx, 2), round(195.0 + sdy, 2)],
        "fxAnchorLocal": [round(10.0 + sdx, 2), round(62.0 + sdy, 2)],
        "fxGuardLocal": [round(115.0 + sdx, 2), round(179.0 + sdy, 2)],
        "zOrder": 10,
    })

    # 3. READ: intact seated body + seamless blink eye patch (read_eyes_closed)
    read_raw, read_rect = raw_poses["read"]
    read_eyes_crop, read_eyes_local = _build_read_eyes_closed_patch(read_raw)
    pose_bodies["read"] = (read_raw, read_rect)
    part_sprites["read_eyes_closed"] = read_eyes_crop
    pose_parts["read"].append({
        "id": "read_eyes_closed",
        "role": "read_eyes_closed",
        "atlas": "knight_poses",
        "localDst": {"x": read_eyes_local[0], "y": read_eyes_local[1], "w": read_eyes_local[2], "h": read_eyes_local[3]},
        "pivotLocal": [round(read_eyes_local[0] + read_eyes_local[2] * 0.5, 2), round(read_eyes_local[1] + read_eyes_local[3] * 0.5, 2)],
        "zOrder": 10,
    })

    # 4. SLEEP: intact grounded nap body
    pose_bodies["sleep"] = raw_poses["sleep"]

    return {
        "poses": pose_bodies,
        "raw_poses": raw_poses,
        "parts": pose_parts,
        "part_sprites": part_sprites,
    }


# ---------------------------------------------------------------------------
# 4 Extra Action master decomposition (leap / command / note / guard)
# with physical translucent magic VFX Color Unmixing + Articulated Parts
# ---------------------------------------------------------------------------

def optical_glow_unmix(
    rgb_u8: np.ndarray,
    *,
    d_floor: float = 6.5,
    d_ref: float = 68.0,
    alpha_gamma: float = 0.84,
    core_alpha_floor: np.ndarray | None = None,
) -> np.ndarray:
    """Exact white-background-conserving optical glow unmixing for luminous translucent VFX.

    Solves C_obs = alpha * C_out + (1 - alpha) * 255 strictly with alpha >= max(255 - C_obs)/255,
    guaranteeing near-zero reconstruction error over #ffffff while lifting enclosed luminous cores
    (via `core_alpha_floor`) so star rings & shield halos glow brightly without dark hollow seams
    or background noise haze on #0b1020.
    """
    rgb = rgb_u8.astype(np.float32)
    d = np.maximum(255.0 - rgb, 0.0)
    d_max = np.max(d, axis=-1)
    chroma = np.max(rgb, axis=-1) - np.min(rgb, axis=-1)

    # Suppress master pure-white compression noise floor (measured max=6 on corners)
    is_noise = (d_max <= d_floor) & (chroma <= max(4.5, d_floor - 1.0))

    a_min = d_max / 255.0
    a_lin = np.clip((d_max - d_floor) / max(d_ref, 1.0), 0.0, 1.0)
    a_base = np.where(is_noise, 0.0, np.maximum(a_min, np.power(a_lin, alpha_gamma)))

    # Keep only faint outer glow pixels supported within 3px of true chromatic VFX strokes
    strong_sig = (d_max >= d_floor + 5.0) | (chroma >= 7.0)
    glow_support = _dilate_bool(strong_sig, 3)
    a_base = np.where(glow_support, a_base, 0.0)

    if core_alpha_floor is not None:
        alpha = np.maximum(a_base, np.clip(core_alpha_floor, 0.0, 0.96))
    else:
        alpha = a_base

    alpha = np.where(alpha < 0.018, 0.0, np.clip(alpha, 0.0, 1.0))

    # Strict white-conserving inversion: C_out = 255 - (255 - C_obs) / alpha
    safe_a = np.maximum(alpha, 1e-4)[..., None]
    c_out = np.clip(255.0 - d / safe_a, 0.0, 255.0)

    rgba = np.zeros((rgb_u8.shape[0], rgb_u8.shape[1], 4), dtype=np.uint8)
    rgba[..., :3] = np.clip(np.round(c_out), 0, 255).astype(np.uint8)
    rgba[..., 3] = np.clip(np.round(alpha * 255.0), 0, 255).astype(np.uint8)
    return rgba


def decompose_actions(actions_rgb: np.ndarray) -> dict[str, Any]:
    """Decompose 1248x832 2x2 extra-actions sheet into 4 crisp transparent sprites (leap/command/note/guard).

    Applies dual-mode unmixing:
      - Opaque body/hair/garments/white sleeves/skirt/quill feathers: strict exterior+gap flood-fill +
        border Color Unmixing (ZERO punched holes inside white sleeves, white skirt, feather vanes, or hair).
      - Translucent VFX (command gold-blue star ring & stars, guard ice-blue shield halo & voids):
        white-conserving optical glow unmixing with enclosed luminous core preservation so both
        #0b1020 dark and #ffffff white backgrounds look radiant and crystal clear.
    """
    h, w, _ = actions_rgb.shape
    assert (w, h) == (1248, 832), f"Expected 1248x832 extra actions master, got {(w, h)}"

    rgb_f = actions_rgb.astype(np.float32)
    r_c, g_c, b_c = rgb_f[..., 0], rgb_f[..., 1], rgb_f[..., 2]
    lum = 0.299 * r_c + 0.587 * g_c + 0.114 * b_c
    d_all = np.max(255.0 - rgb_f, axis=-1)
    chroma_all = np.max(rgb_f, axis=-1) - np.min(rgb_f, axis=-1)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)

    base_rgba = unmix_white_background(
        actions_rgb,
        extra_bg_seeds=ACTIONS_EXTRA_BG_SEEDS,
        white_tol=7,
        chroma_tol=6,
        band_width=3,
    )
    res_rgba = base_rgba.copy()

    # Protect note's thin-outlined open white paper page top-left edge from ring2/ring3 bleed-through
    note_page_inner = _poly_mask((h, w), [
        (269, 596), (281, 591), (299, 600), (305, 610), (275, 605),
    ]) & (res_rgba[..., 3] > 60) & (d_all >= 6.0)
    res_rgba[..., 3] = np.where(note_page_inner, 255, res_rgba[..., 3])
    res_rgba[..., :3] = np.where(note_page_inner[..., None], actions_rgb, res_rgba[..., :3])

    # 1. COMMAND floating gold-blue star ring & luminous 4-point sparkles
    #    Stays cleanly clear of fingertip (746, 159) and right hair contour (x >= 780).
    cmd_ring_poly = _poly_mask((h, w), [
        (668, 156), (684, 114), (724, 88), (766, 92), (781, 112),
        (779, 138), (768, 151), (754, 153), (743, 155), (739, 168),
        (734, 185), (710, 200), (670, 186),
    ])

    # Identify luminous star cores strictly enclosed inside the 3 golden 4-point star borders
    cmd_stroke = cmd_ring_poly & ((d_all >= 17.0) | (chroma_all >= 12.0))
    star_rois = (
        ((xx - 722.0) ** 2 + (yy - 130.0) ** 2 <= 24.0 ** 2)
        | ((xx - 746.0) ** 2 + (yy - 106.0) ** 2 <= 13.0 ** 2)
        | ((xx - 708.0) ** 2 + (yy - 183.0) ** 2 <= 13.0 ** 2)
    )
    star_wall = cmd_stroke | (star_rois & (d_all >= 13.0))
    ext_cmd = np.zeros((h, w), dtype=np.bool_)
    q_cmd: deque[tuple[int, int]] = deque()
    for y0_s, x0_s in ((86, 668), (86, 780), (200, 668), (200, 780), (146, 725)):
        if not star_wall[y0_s, x0_s]:
            ext_cmd[y0_s, x0_s] = True
            q_cmd.append((y0_s, x0_s))
    while q_cmd:
        cy_s, cx_s = q_cmd.popleft()
        for ny_s, nx_s in ((cy_s - 1, cx_s), (cy_s + 1, cx_s), (cy_s, cx_s - 1), (cy_s, cx_s + 1)):
            if 82 <= ny_s <= 206 and 664 <= nx_s <= 786 and not ext_cmd[ny_s, nx_s] and not star_wall[ny_s, nx_s]:
                ext_cmd[ny_s, nx_s] = True
                q_cmd.append((ny_s, nx_s))
    enclosed_star_cores = star_rois & (~ext_cmd) & (~star_wall) & cmd_ring_poly

    # Luminous inner ribbon cores sandwiched tightly between the ice-blue / gold orbital lines
    band_closed = _erode_bool(_dilate_bool(cmd_stroke & (~star_rois), 2), 2)
    band_inner_core = cmd_ring_poly & band_closed & (~cmd_stroke) & (~star_rois) & (d_all >= 3.0)

    cmd_core_floor = np.zeros((h, w), dtype=np.float32)
    star_core_soft = _gaussian_blur_f32(
        (enclosed_star_cores | (star_rois & cmd_stroke & (d_all < 48.0))).astype(np.float32),
        1.0,
    )
    cmd_core_floor = np.maximum(cmd_core_floor, np.where(star_rois, star_core_soft * 0.90, 0.0))
    band_core_soft = _gaussian_blur_f32(band_inner_core.astype(np.float32), 0.9)
    cmd_core_floor = np.maximum(cmd_core_floor, band_core_soft * 0.74)

    glow_cmd = optical_glow_unmix(
        actions_rgb,
        d_floor=6.5,
        d_ref=58.0,
        alpha_gamma=0.82,
        core_alpha_floor=cmd_core_floor,
    )
    res_rgba[cmd_ring_poly] = glow_cmd[cmd_ring_poly]

    # 2. GUARD ice-blue translucent shield ring & quadrant voids:
    #    Pixel-accurate solid protection measured from 8x grid so silver hair locks, pink fingertips,
    #    black glove, white cuff, dark blue cape, and all 8 gold/sapphire star points remain 100% crisp!
    char_solid_poly = (
        # Leftmost upper floating silver hair curl tip above shield ring
        _poly_mask((h, w), [(775, 554), (788, 554), (788, 574), (776, 570)])
        # Main silver hair mass behind upper-right shield
        | _poly_mask((h, w), [
            (788, 545), (845, 545), (845, 622), (812, 622), (808, 603),
            (802, 592), (795, 585), (790, 574), (788, 560),
        ])
        # 4 pink fingertips + gloved hand + white sleeve + right cape
        | _poly_mask((h, w), [
            (773, 604), (779, 597), (791, 598), (792, 608), (800, 613),
            (812, 613), (845, 613), (845, 735), (772, 735), (774, 700),
            (794, 672), (806, 658), (806, 645), (797, 640), (788, 639),
        ])
        # Opaque lower-right dark navy cape behind shield (shield glow rendered on cape stays solid!)
        | _poly_mask((h, w), [
            (766, 678), (796, 661), (826, 644), (845, 644), (845, 735), (766, 735),
        ])
        # Lower-left dark cape wing strictly below shield ring
        | _poly_mask((h, w), [
            (722, 735), (736, 704), (754, 691), (780, 691), (780, 735),
        ])
    )
    # Central opaque 8-point gold & sapphire crystal star + 4 floating corner gold diamonds
    star_solid_poly = (
        _poly_mask((h, w), [
            (763, 553), (768, 584), (774, 614), (802, 626), (828, 631),
            (802, 636), (774, 648), (768, 678), (763, 715), (758, 678),
            (752, 648), (724, 636), (702, 631), (724, 627), (752, 616), (758, 584),
        ])
        | _poly_mask((h, w), [(720, 578), (733, 585), (737, 597), (725, 590)])  # UL diamond
        | _poly_mask((h, w), [(811, 577), (804, 590), (794, 597), (799, 586)])  # UR diamond
        | _poly_mask((h, w), [(720, 683), (726, 671), (736, 665), (732, 677)])  # LL diamond
        | _poly_mask((h, w), [(809, 684), (796, 676), (794, 666), (805, 673)])  # LR diamond
        | _poly_mask((h, w), [(739, 603), (756, 614), (750, 622)])
        | _poly_mask((h, w), [(788, 603), (770, 614), (776, 622)])
        | _poly_mask((h, w), [(739, 660), (756, 648), (750, 640)])
        | _poly_mask((h, w), [(788, 660), (770, 648), (776, 640)])
    )
    # Protect all opaque warm gold/brown/skin pixels & dark metal lineart
    is_warm_solid = ((r_c >= b_c - 1.0) & (lum < 238.0)) | (lum < 142.0)

    r_sh = np.hypot((xx - 763.0) / 53.5, (yy - 631.0) / 62.5)
    shield_zone = (r_sh <= 1.24) & (xx >= 700) & (xx <= 828) & (yy >= 554) & (yy <= 712)

    # Preserve luminous icy cyan-white core sandwiched between the concentric double rings (zero dark seam!)
    cyan_ring_band = (r_sh >= 0.85) & (r_sh <= 1.03)
    cyan_pix = (b_c >= g_c - 3.0) & (g_c >= r_c + 2.0) & (b_c >= r_c + 5.0)
    ring_closed = _erode_bool(_dilate_bool(shield_zone & cyan_pix & (d_all >= 14.0), 3), 3)
    guard_ring_core = (
        shield_zone & cyan_ring_band & ring_closed
        & (~char_solid_poly) & (~star_solid_poly) & (~is_warm_solid)
    )
    guard_core_floor = _gaussian_blur_f32(guard_ring_core.astype(np.float32), 0.9) * 0.78

    is_cyan_or_void = (
        shield_zone
        & (~char_solid_poly)
        & (~star_solid_poly)
        & (~is_warm_solid)
        & (
            ((b_c >= g_c - 3.0) & (g_c >= r_c + 1.0) & (b_c >= r_c + 4.0) & (lum > 142.0))
            | ((lum > 236.0) & (b_c >= r_c - 3.0))
        )
    )
    guard_fx_mask = is_cyan_or_void | (
        _dilate_bool(is_cyan_or_void, 1)
        & shield_zone
        & (~char_solid_poly)
        & (~star_solid_poly)
        & (~is_warm_solid)
        & (lum > 180.0)
        & (b_c >= r_c - 2.0)
    )

    glow_guard = optical_glow_unmix(
        actions_rgb,
        d_floor=6.5,
        d_ref=68.0,
        alpha_gamma=0.84,
        core_alpha_floor=guard_core_floor,
    )
    res_rgba[guard_fx_mask] = glow_guard[guard_fx_mask]
    res_rgba = edge_pad_rgba(res_rgba, iters=4)

    # Clean non-overlapping quadrant ROIs for the 4 extra actions
    quads = {
        "leap": (135, 20, 560, 426),
        "command": (655, 26, 1060, 426),
        "note": (240, 430, 550, 822),
        "guard": (688, 430, 1072, 825),
    }
    raw_sprites: dict[str, tuple[np.ndarray, tuple[int, int, int, int]]] = {}
    for name, (x0, y0, x1, y1) in quads.items():
        sub = res_rgba[y0:y1, x0:x1]
        crop, rel_rect = tight_crop_rgba(sub, pad=2, alpha_thresh=4)
        raw_sprites[name] = (crop, (x0 + rel_rect[0], y0 + rel_rect[1], rel_rect[2], rel_rect[3]))

    action_bodies: dict[str, tuple[np.ndarray, tuple[int, int, int, int]]] = {}
    action_parts: dict[str, list[dict[str, Any]]] = {"leap": [], "command": [], "note": [], "guard": []}
    part_sprites: dict[str, np.ndarray] = {}

    # 1. LEAP: intact airborne action body
    action_bodies["leap"] = raw_sprites["leap"]

    # 2. COMMAND: split floating gold-blue star-ring (command_ring) + pointing right arm (command_arm)
    cmd_raw, cmd_rect = raw_sprites["command"]
    ch, cw = cmd_raw.shape[:2]
    cdx, cdy = (cw - 377) // 2, (ch - 393) // 2
    cs = lambda x, y: (x + cdx, y + cdy)
    c_rgb = cmd_raw[..., :3].astype(np.float32)
    c_r, c_g, c_b = c_rgb[..., 0], c_rgb[..., 1], c_rgb[..., 2]
    c_lum = 0.299 * c_r + 0.587 * c_g + 0.114 * c_b
    c_yy, c_xx = np.mgrid[0:ch, 0:cw].astype(np.float32)

    # 2a. Floating gold-blue star ring (strictly separated from fingertip at (79, 126) & hair x >= 114)
    cmd_ring_local_poly = [
        cs(2, 118), cs(22, 80), cs(64, 58), cs(106, 62), cs(116, 82),
        cs(114, 112), cs(102, 121), cs(86, 121), cs(74, 125), cs(66, 146),
        cs(58, 165), cs(32, 164), cs(2, 146),
    ]
    cmd_ring_mask = _poly_mask((ch, cw), cmd_ring_local_poly) & (cmd_raw[..., 3] > 2)
    cmd_ring_full = np.zeros((ch, cw, 4), dtype=np.uint8)
    cmd_ring_full[cmd_ring_mask] = cmd_raw[cmd_ring_mask]
    cmd_ring_crop, cmd_ring_local = tight_crop_rgba(cmd_ring_full, pad=3, alpha_thresh=3)

    cmd_no_ring = cmd_raw.copy()
    cmd_no_ring[cmd_ring_mask, 3] = 0

    # 2b. Pointing right arm (index-finger hand + black glove + gold-trimmed white sleeve)
    cmd_hair_zone = _poly_mask((ch, cw), [
        cs(106, 114), cs(174, 114), cs(174, 180), cs(146, 170), cs(120, 156), cs(106, 148),
    ])
    cmd_hair_protect = cmd_hair_zone & (c_lum > 152.0) & ((c_b - c_r) >= -3.0)
    cmd_arm_poly = [
        cs(74, 122), cs(86, 122), cs(104, 144), cs(122, 156), cs(144, 168),
        cs(166, 178), cs(178, 188), cs(172, 200), cs(154, 208), cs(126, 215),
        cs(104, 217), cs(94, 202), cs(94, 176), cs(84, 168), cs(73, 164),
        cs(73, 144),
    ]
    c_dist_sh = np.hypot((c_xx - (162 + cdx)) / 16.0, (c_yy - (188 + cdy)) / 18.0)
    c_inner_side = c_xx > (158 + cdx)
    c_soft_root = np.where(c_inner_side, np.clip((1.08 - c_dist_sh) / 0.42, 0.0, 1.0), 1.0)

    # Heal ONLY the tight navy cape inner corner strictly inside natural cape diagonal (no protruding square block!)
    cmd_cape_heal = _poly_mask((ch, cw), [
        cs(144, 204), cs(162, 198), cs(164, 216), cs(138, 216),
    ]) & (cmd_no_ring[..., 3] > 20)
    cmd_navy_valid = (c_lum < 125.0) & ((c_b - c_r) > 10.0) & (c_yy >= 198 + cdy) & (c_xx >= 122 + cdx) & (c_xx <= 185 + cdx)

    cmd_body, cmd_arm_crop, cmd_arm_local = _extract_articulated_limb(
        cmd_no_ring,
        cmd_arm_poly,
        erase_poly=[
            cs(70, 120), cs(90, 122), cs(114, 150), cs(142, 166), cs(162, 178),
            cs(162, 206), cs(144, 214), cs(132, 218), cs(94, 218), cs(90, 176), cs(70, 166),
        ],
        protect_mask=cmd_hair_protect,
        inpaint_regions=[(cmd_cape_heal, cmd_navy_valid)],
        soft_root_mask=c_soft_root,
        limb_pad=3,
    )
    action_bodies["command"] = (cmd_body, cmd_rect)
    part_sprites["command_arm"] = cmd_arm_crop
    part_sprites["command_ring"] = cmd_ring_crop
    action_parts["command"].extend([
        {
            "id": "command_arm",
            "role": "command_arm",
            "atlas": "actions",
            "localDst": {"x": cmd_arm_local[0], "y": cmd_arm_local[1], "w": cmd_arm_local[2], "h": cmd_arm_local[3]},
            "pivotLocal": [round(162.0 + cdx, 2), round(187.0 + cdy, 2)],
            "zOrder": 10,
        },
        {
            "id": "command_ring",
            "role": "command_ring",
            "atlas": "actions",
            "localDst": {"x": cmd_ring_local[0], "y": cmd_ring_local[1], "w": cmd_ring_local[2], "h": cmd_ring_local[3]},
            "pivotLocal": [round(61.0 + cdx, 2), round(108.0 + cdy, 2)],
            "zOrder": 20,
        },
    ])

    # 3. NOTE: extract starlight quill pen + writing right hand (note_quill_hand) & heal hair/page underneath
    note_raw, note_rect = raw_sprites["note"]
    nh, nw = note_raw.shape[:2]
    ndx, ndy = (nw - 277) // 2, (nh - 388) // 2
    ns = lambda x, y: (x + ndx, y + ndy)
    n_rgb = note_raw[..., :3].astype(np.float32)
    n_r, n_g, n_b = n_rgb[..., 0], n_rgb[..., 1], n_rgb[..., 2]
    n_lum = 0.299 * n_r + 0.587 * n_g + 0.114 * n_b

    # Protect floating dark-outlined silver hair tip passing behind mid-quill & lower curled lock
    note_hair_tip = _poly_mask((nh, nw), [ns(36, 108), ns(54, 88), ns(60, 96), ns(43, 114)]) & ((n_r - n_b) < 2.0) & (n_lum < 215.0)
    note_lower_curl = _poly_mask((nh, nw), [ns(28, 130), ns(39, 138), ns(47, 148), ns(49, 162), ns(34, 158), ns(28, 142)])

    note_quill_poly = [
        ns(8, 84), ns(20, 84), ns(36, 100), ns(50, 122), ns(61, 146),
        ns(65, 156), ns(72, 160), ns(72, 174), ns(67, 184), ns(60, 184),
        ns(54, 174), ns(46, 166), ns(47, 156), ns(50, 148), ns(36, 138),
        ns(22, 124), ns(12, 106),
    ]
    # Heal ONLY the real silver hair mass following the natural curved outer hair lock (no vertical edge!) & narrow warm page rim
    note_hair_heal = _poly_mask((nh, nw), [
        ns(58, 124), ns(65, 126), ns(70, 150), ns(70, 162), ns(56, 160), ns(52, 146),
    ]) & (note_raw[..., 3] > 20)
    note_hair_valid = (n_lum >= 165.0) & ((n_b - n_r) >= -2.0) & (note_raw[..., 3] > 200)

    note_page_heal = _poly_mask((nh, nw), [
        ns(47, 165), ns(58, 164), ns(68, 168), ns(68, 179), ns(56, 179), ns(48, 171),
    ]) & (note_raw[..., 3] > 20)
    note_page_valid = (n_r >= 205.0) & (n_g >= 198.0) & (n_b >= 176.0) & ((n_r - n_b) >= 4.0) & (note_raw[..., 3] > 220)

    note_body, note_quill_crop, note_quill_local = _extract_articulated_limb(
        note_raw,
        note_quill_poly,
        erase_poly=note_quill_poly,
        protect_mask=note_hair_tip | note_lower_curl,
        inpaint_regions=[
            (note_hair_heal & (~note_lower_curl), note_hair_valid),
            (note_page_heal, note_page_valid),
        ],
        limb_pad=3,
    )
    action_bodies["note"] = (note_body, note_rect)
    part_sprites["note_quill_hand"] = note_quill_crop
    action_parts["note"].append({
        "id": "note_quill_hand",
        "role": "note_quill_hand",
        "atlas": "actions",
        "localDst": {"x": note_quill_local[0], "y": note_quill_local[1], "w": note_quill_local[2], "h": note_quill_local[3]},
        "pivotLocal": [round(63.0 + ndx, 2), round(177.0 + ndy, 2)],
        "fxAnchorLocal": [round(64.0 + ndx, 2), round(180.0 + ndy, 2)],
        "zOrder": 10,
    })

    # 4. GUARD: extract luminous 8-point gold/sapphire star shield + symmetric pure optical-unmixed cyan halo!
    grd_raw, grd_rect = raw_sprites["guard"]
    gh, gw = grd_raw.shape[:2]
    gdx, gdy = (gw - 368) // 2, (gh - 390) // 2
    gs = lambda x, y: (x + gdx, y + gdy)
    g_rgb = grd_raw[..., :3].astype(np.float32)
    g_r, g_g, g_b = g_rgb[..., 0], g_rgb[..., 1], g_rgb[..., 2]
    g_lum = 0.299 * g_r + 0.587 * g_g + 0.114 * g_b
    g_yy, g_xx = np.mgrid[0:gh, 0:gw].astype(np.float32)
    sh_cx, sh_cy = 69.0 + gdx, 201.0 + gdy

    # Opaque 8-point star (extending apex cleanly to y=112 so 0 top gold fragment remains!) + 4 floating corner diamonds
    grd_star_mask = (
        _poly_mask((gh, gw), [
            gs(69, 112), gs(75, 146), gs(81, 181), gs(108, 194), gs(139, 200),
            gs(108, 206), gs(81, 219), gs(75, 250), gs(69, 288), gs(63, 250),
            gs(57, 219), gs(30, 206), gs(6, 200), gs(30, 194), gs(57, 181), gs(63, 146),
        ])
        | _poly_mask((gh, gw), [gs(25, 146), gs(39, 155), gs(43, 166), gs(30, 159)])   # UL diamond
        | _poly_mask((gh, gw), [gs(119, 144), gs(111, 160), gs(99, 168), gs(104, 154)])  # UR diamond
        | _poly_mask((gh, gw), [gs(25, 253), gs(31, 241), gs(42, 234), gs(37, 246)])   # LL diamond
        | _poly_mask((gh, gw), [gs(116, 255), gs(102, 246), gs(100, 234), gs(112, 242)])  # LR diamond
        | _poly_mask((gh, gw), [gs(44, 171), gs(62, 184), gs(56, 192)])
        | _poly_mask((gh, gw), [gs(95, 171), gs(76, 184), gs(82, 192)])
        | _poly_mask((gh, gw), [gs(44, 230), gs(62, 218), gs(56, 210)])
        | _poly_mask((gh, gw), [gs(95, 230), gs(76, 218), gs(82, 210)])
    ) & (grd_raw[..., 3] > 8)

    # Pure luminous cyan double ring: mirror clean left half across sh_cx so right half has 0 dark mud
    r_ell = np.hypot((g_xx - sh_cx) / 53.5, (g_yy - sh_cy) / 63.0)
    left_pure_halo = (
        (g_xx <= sh_cx + 1.0)
        & (r_ell >= 0.45) & (r_ell <= 1.24)
        & (g_yy >= 122 + gdy) & (g_yy <= 282 + gdy)
        & (~grd_star_mask)
        & (grd_raw[..., 3] > 4)
        & (~_poly_mask((gh, gw), [gs(38, 288), gs(46, 266), gs(68, 260), gs(68, 288)]))
    )
    shield_full = np.zeros((gh, gw, 4), dtype=np.uint8)
    shield_full[left_pure_halo] = grd_raw[left_pure_halo]
    ly_h, lx_h = np.where(left_pure_halo)
    rx_m = np.round(2.0 * sh_cx - lx_h).astype(np.int32)
    valid_m = (rx_m >= 0) & (rx_m < gw)
    ly_v, lx_v, rx_v = ly_h[valid_m], lx_h[valid_m], rx_m[valid_m]
    shield_full[ly_v, rx_v] = grd_raw[ly_v, lx_v]
    star_layer = np.zeros((gh, gw, 4), dtype=np.uint8)
    star_layer[grd_star_mask] = grd_raw[grd_star_mask]
    shield_full = alpha_composite_over(shield_full, star_layer, 0, 0)
    shield_crop, shield_local = tight_crop_rgba(shield_full, pad=3, alpha_thresh=3)

    # 4b. Repair guard_body cleanly: keep ONLY real Saber silhouette (floating left curl, main hair, raised right hand,
    #     torso, and lower navy cape) so ZERO floating shield tips, ZERO cyan upper-ring ghosts, and ZERO grey air-blocks remain!
    grd_body = grd_raw.copy()
    grd_body_keep = (
        # Upper-left floating silver hair curl strictly above shield ring
        _poly_mask((gh, gw), [gs(82, 114), gs(100, 114), gs(100, 142), gs(82, 138)])
        # Main hair + head + raised right hand (x >= 118) + torso + lower navy cape diagonal
        | _poly_mask((gh, gw), [
            gs(100, 110), gs(368, 110), gs(368, 390), gs(40, 390),
            gs(46, 272), gs(78, 248), gs(108, 224), gs(122, 206),
            gs(120, 168), gs(112, 160), gs(102, 152),
        ])
    )
    # Erase every external shield/halo/star pixel outside true character body (including apex up to y=110!)
    grd_ext_clear = (
        grd_star_mask
        | ((r_ell <= 1.32) & (g_xx <= 126 + gdx))
        | _poly_mask((gh, gw), [gs(58, 108), gs(82, 108), gs(82, 152), gs(58, 152)])
    ) & (~grd_body_keep)
    ext_soft = _gaussian_blur_f32(grd_ext_clear.astype(np.float32), 0.55)
    grd_body[..., 3] = np.clip(
        np.round(grd_body[..., 3].astype(np.float32) * (1.0 - np.clip(ext_soft * 1.18, 0.0, 1.0))),
        0,
        255,
    ).astype(np.uint8)

    # Inside true body silhouette only: heal (a) cyan/diamond overlap on silver hair tips, (b) narrow right star tip on glove,
    # and (c) lower star/diamond/cyan halo streaks on dark navy cape
    is_cyan_streak = (
        grd_body_keep
        & (r_ell >= 0.78) & (r_ell <= 1.12)
        & (g_xx >= sh_cx + 12.0)
        & (g_yy >= 134 + gdy) & (g_yy <= 286 + gdy)
        & (g_b >= g_g - 3.0) & (g_g >= g_r + 5.0) & (g_b >= g_r + 12.0)
        & (g_lum >= 108.0)
        & (~grd_star_mask)
        & (grd_body[..., 3] > 170)
    )
    is_cyan_streak = _dilate_4(is_cyan_streak, 1) & grd_body_keep & ((g_r - g_b) < 2.0)

    grd_hair_heal = (
        ((grd_star_mask | is_cyan_streak) & _poly_mask((gh, gw), [gs(98, 136), gs(124, 136), gs(124, 166), gs(98, 166)]))
    ) & grd_body_keep & (grd_body[..., 3] > 180)
    grd_hair_valid = (g_lum >= 175.0) & ((g_b - g_r) >= -4.0) & ((g_b - g_r) <= 22.0) & (~grd_hair_heal) & (grd_body[..., 3] > 200)

    grd_glove_heal = (
        (grd_star_mask & _poly_mask((gh, gw), [gs(118, 192), gs(140, 192), gs(140, 210), gs(118, 210)]))
    ) & grd_body_keep & (grd_body[..., 3] > 180)
    grd_dark_valid = (g_lum < 115.0) & (~grd_star_mask) & (~grd_glove_heal) & (grd_body[..., 3] > 200)

    grd_cape_heal = (
        (grd_star_mask & _poly_mask((gh, gw), [gs(52, 224), gs(124, 224), gs(124, 286), gs(52, 286)]))
        | (is_cyan_streak & (g_yy >= 218 + gdy))
    ) & grd_body_keep & (grd_body[..., 3] > 170)
    grd_navy_valid = (g_lum < 148.0) & ((g_b - g_r) > 10.0) & (~grd_star_mask) & (~grd_cape_heal) & (grd_body[..., 3] > 200)

    if np.any(grd_hair_heal):
        grd_body[..., :3] = harmonic_inpaint(grd_body[..., :3], grd_hair_heal, boundary_valid=grd_hair_valid, iters=220, feather_to_valid_only=True)
    if np.any(grd_glove_heal):
        grd_body[..., :3] = harmonic_inpaint(grd_body[..., :3], grd_glove_heal, boundary_valid=grd_dark_valid, iters=220, feather_to_valid_only=True)
    if np.any(grd_cape_heal):
        grd_body[..., :3] = harmonic_inpaint(grd_body[..., :3], grd_cape_heal, boundary_valid=grd_navy_valid, iters=260, feather_to_valid_only=True)
    grd_body = edge_pad_rgba(grd_body, iters=3)

    action_bodies["guard"] = (grd_body, grd_rect)
    part_sprites["guard_shield"] = shield_crop
    action_parts["guard"].append({
        "id": "guard_shield",
        "role": "guard_shield",
        "atlas": "actions",
        "localDst": {"x": shield_local[0], "y": shield_local[1], "w": shield_local[2], "h": shield_local[3]},
        "pivotLocal": [round(sh_cx, 2), round(sh_cy, 2)],
        "zOrder": 20,
    })

    return {
        "full_rgba": res_rgba,
        "sprites": action_bodies,
        "raw_sprites": raw_sprites,
        "parts": action_parts,
        "part_sprites": part_sprites,
    }


# ---------------------------------------------------------------------------
# Shelf Atlas Packer (deterministic, padded, zero bleed)
# ---------------------------------------------------------------------------

def pack_atlas(
    items: list[tuple[str, np.ndarray]],
    width: int,
    height: int,
    pad: int = 8,
) -> tuple[np.ndarray, dict[str, dict[str, int]]]:
    """Deterministic shelf-packer with explicit padding and pre-padded transparent RGB."""
    atlas = np.zeros((height, width, 4), dtype=np.uint8)
    rects: dict[str, dict[str, int]] = {}

    # Pack largest height items first (preserving body_base first when large)
    ordered = sorted(items, key=lambda kv: (-kv[1].shape[0], -kv[1].shape[1], kv[0]))
    cur_x = pad
    cur_y = pad
    row_h = 0

    for name, img in ordered:
        ih, iw = img.shape[:2]
        if cur_x + iw + pad > width:
            cur_x = pad
            cur_y += row_h + pad
            row_h = 0
        if cur_y + ih + pad > height:
            raise RuntimeError(
                f"Atlas {width}x{height} overflow while packing '{name}' ({iw}x{ih}) at y={cur_y}"
            )
        atlas[cur_y : cur_y + ih, cur_x : cur_x + iw] = img
        rects[name] = {"x": int(cur_x), "y": int(cur_y), "w": int(iw), "h": int(ih)}
        cur_x += iw + pad
        row_h = max(row_h, ih)

    return atlas, rects


def pack_hero_left_atlas(
    sprites: dict[str, tuple[np.ndarray, tuple[int, int, int, int]]],
    hero_key: str,
    width: int,
    height: int,
    pad: int = 8,
) -> tuple[np.ndarray, dict[str, dict[str, int]]]:
    """Deterministic layout keeping the primary full-body sprite at 1:1 in upper-left,
    filling the right column in shelves before spilling into the bottom band."""
    atlas = np.zeros((height, width, 4), dtype=np.uint8)
    rects: dict[str, dict[str, int]] = {}

    hero_img = sprites[hero_key][0]
    hh, hw = hero_img.shape[:2]
    if pad + hw + pad > width or pad + hh + pad > height:
        raise RuntimeError(f"Hero sprite '{hero_key}' ({hw}x{hh}) exceeds atlas {width}x{height}")
    atlas[pad : pad + hh, pad : pad + hw] = hero_img
    rects[hero_key] = {"x": pad, "y": pad, "w": int(hw), "h": int(hh)}

    right_x0 = pad + hw + pad
    rx, ry, rrow_h = right_x0, pad, 0
    bot_y0 = pad + hh + pad
    bx, by, brow_h = pad, bot_y0, 0

    others = [(k, v[0]) for k, v in sprites.items() if k != hero_key]
    others.sort(key=lambda kv: (-kv[1].shape[0], -kv[1].shape[1], kv[0]))

    for name, img in others:
        ih, iw = img.shape[:2]
        placed = False
        if rx + iw + pad <= width and ry + ih + pad <= height:
            atlas[ry : ry + ih, rx : rx + iw] = img
            rects[name] = {"x": int(rx), "y": int(ry), "w": int(iw), "h": int(ih)}
            rx += iw + pad
            rrow_h = max(rrow_h, ih)
            placed = True
        elif right_x0 + iw + pad <= width and ry + rrow_h + pad + ih + pad <= height:
            rx = right_x0
            ry += rrow_h + pad
            rrow_h = ih
            atlas[ry : ry + ih, rx : rx + iw] = img
            rects[name] = {"x": int(rx), "y": int(ry), "w": int(iw), "h": int(ih)}
            rx += iw + pad
            placed = True

        if not placed:
            if bx + iw + pad > width:
                bx = pad
                by += brow_h + pad
                brow_h = 0
            if by + ih + pad > height:
                raise RuntimeError(f"Atlas {width}x{height} overflow on '{name}' ({iw}x{ih})")
            atlas[by : by + ih, bx : bx + iw] = img
            rects[name] = {"x": int(bx), "y": int(by), "w": int(iw), "h": int(ih)}
            bx += iw + pad
            brow_h = max(brow_h, ih)

    return atlas, rects


def pack_knight_rig_atlas(sprites: dict[str, tuple[np.ndarray, tuple[int, int, int, int]]]) -> tuple[np.ndarray, dict[str, dict[str, int]]]:
    """Dedicated 1280x1280 layout keeping body_base at 1:1 full resolution in upper-left."""
    return pack_hero_left_atlas(sprites, "body_base", 1280, 1280, pad=8)


def pack_poses_atlas(poses_decomposed: dict[str, Any]) -> tuple[np.ndarray, dict[str, dict[str, int]]]:
    """Pack 4 pose bodies + articulated limb/eye parts cleanly into 1024x1024 transparent WebP atlas (0 new files)."""
    items: list[tuple[str, np.ndarray]] = []
    for name in ("wave", "read", "sword", "sleep"):
        items.append((name, poses_decomposed["poses"][name][0]))
    for pname, pimg in sorted(poses_decomposed.get("part_sprites", {}).items()):
        items.append((pname, pimg))
    return pack_atlas(items, width=1024, height=1024, pad=8)


def pack_actions_atlas(actions_decomposed: dict[str, Any]) -> tuple[np.ndarray, dict[str, dict[str, int]]]:
    """Pack 4 extra action bodies + articulated limb/VFX parts cleanly into 1024x1024 transparent WebP atlas."""
    items: list[tuple[str, np.ndarray]] = []
    for name in ("leap", "command", "note", "guard"):
        items.append((name, actions_decomposed["sprites"][name][0]))
    for pname, pimg in sorted(actions_decomposed.get("part_sprites", {}).items()):
        items.append((pname, pimg))
    return pack_atlas(items, width=1024, height=1024, pad=8)


# ---------------------------------------------------------------------------
# 2D Master-Art Peeking Knight Gloves (512x384, replaces legacy 3D clay paws)
# ---------------------------------------------------------------------------

def _trim_knight_paws_sleeve(hand_rgba: np.ndarray, *, is_right: bool = False) -> np.ndarray:
    """Smoothly trim the bulky upper-wrist puffy white sleeve while preserving the entire
    gold-trimmed navy fingerless knight glove & 5 fingers with clean dark-outline edges."""
    arr = hand_rgba[:, ::-1].copy() if is_right else hand_rgba.copy()
    h, w, _ = arr.shape
    keep_poly = [
        (0, h),
        (0, 75),
        (82, 54),
        (114, 38),
        (133, 34),
        (139, 39),
        (142, 48),
        (162, 44),
        (180, 43),
        (195, 58),
        (209, 80),
        (216, 102),
        (215, 119),
        (205, 132),
        (192, 144),
        (196, h),
    ]
    keep_mask = _poly_mask((h, w), keep_poly).astype(np.float32)
    soft_keep = np.clip(_gaussian_blur_f32(keep_mask, 0.95) * 1.06, 0.0, 1.0)

    inner_safe = _poly_mask(
        (h, w),
        [
            (0, h),
            (0, 82),
            (112, 44),
            (132, 38),
            (141, 52),
            (176, 47),
            (206, 86),
            (209, 118),
            (192, 138),
            (195, h),
        ],
    )
    rgb = arr[..., :3].astype(np.float32)
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    is_sleeve_bleed = (~inner_safe) & (lum > 180.0) & ((r - b) < 16.0)
    sleeve_soft = _gaussian_blur_f32(is_sleeve_bleed.astype(np.float32), 0.9)
    final_keep = np.where(inner_safe, 1.0, soft_keep * (1.0 - np.clip(sleeve_soft * 1.35, 0.0, 1.0)))

    out = arr.copy()
    new_a = out[..., 3].astype(np.float32) * final_keep
    edge_trim = (~inner_safe) & (new_a > 6.0) & (new_a < 245.0)
    if np.any(edge_trim):
        ink = np.array([56.0, 48.0, 68.0], dtype=np.float32)
        t = np.clip((245.0 - new_a) / 239.0, 0.0, 0.85)[..., None]
        bright_edge = edge_trim & (lum > 140.0)
        rgb = np.where(bright_edge[..., None], rgb * (1.0 - t) + ink * t, rgb)
        out[..., :3] = np.clip(np.round(rgb), 0, 255).astype(np.uint8)
    out[..., 3] = np.clip(np.round(np.where(new_a < 8.0, 0.0, new_a)), 0, 255).astype(np.uint8)

    if is_right:
        out = out[:, ::-1].copy()
    trimmed, _ = tight_crop_rgba(out, pad=4, alpha_thresh=4)
    return trimmed


def build_knight_paws_2d(paws_rgb: np.ndarray) -> dict[str, np.ndarray]:
    """Extract, refine & align 2D anime knight fingerless gloves onto 512x384 composer rim (rim_y=311).

    Visual polish:
      1. Trims bulky protruding white puffy sleeves along the gold cuff rim so the wrists merge
         naturally with Saber's shoulders & collar (zero detached-sleeve look).
      2. Scales each hand down ~21.3% (sc=0.285 vs legacy 0.362) and pulls centers inward to
         cx=194 / cx=318 to match Saber's chibi shoulder width while leaving chin & star brooch clear.
      3. Gently levels each hand (+4.5 / -4.5 deg) and locks fingertips to y=311..338 with palms
         resting flush on y~283..312 over composer rim_y=311.
      4. Bakes a restrained dual-tier contact shadow strictly beneath the rim (y >= 308..311)
         so both dark blue-rim and light gray-blue-rim composers show natural grounded grip.
    """
    h, w, _ = paws_rgb.shape
    assert (w, h) == (1152, 864), f"Expected 1152x864 2D knight paws master, got {(w, h)}"

    full_rgba = unmix_white_background(
        paws_rgb,
        white_tol=7,
        chroma_tol=6,
        band_width=3,
    )
    mid_x = w // 2
    left_crop, _ = tight_crop_rgba(full_rgba[:, :mid_x], pad=4, alpha_thresh=4)
    right_crop, _ = tight_crop_rgba(full_rgba[:, mid_x:], pad=4, alpha_thresh=4)

    # Legacy placement preserved strictly for side-by-side audit comparison (never shipped)
    legacy_canvas = np.zeros((384, 512, 4), dtype=np.uint8)
    for crop, cx in ((left_crop, 164), (right_crop, 348)):
        ch, cw = crop.shape[:2]
        sc_old = 96.0 / max(cw, 1)
        nw = int(round(cw * sc_old))
        nh = int(round(ch * sc_old))
        resized_old = np.array(
            Image.fromarray(crop, mode="RGBA").resize((nw, nh), Image.Resampling.LANCZOS),
            dtype=np.uint8,
        )
        legacy_canvas = alpha_composite_over(legacy_canvas, resized_old, int(round(cx - nw * 0.5)), 268)

    left_trim = _trim_knight_paws_sleeve(left_crop, is_right=False)
    right_trim = _trim_knight_paws_sleeve(right_crop, is_right=True)

    hands_canvas = np.zeros((384, 512, 4), dtype=np.uint8)
    hand_scale = 0.285  # ~21.3% smaller than legacy 0.362
    bottom_y = 341      # palms settle flush over rim_y=311 (y~287..312), 5 fingers grip firmly across y=311..341
    for trim, cx, rot_deg in ((left_trim, 194, 4.5), (right_trim, 318, -4.5)):
        pil = Image.fromarray(trim, mode="RGBA").rotate(rot_deg, resample=Image.Resampling.BICUBIC, expand=True)
        rot_arr, _ = tight_crop_rgba(np.array(pil, dtype=np.uint8), pad=2, alpha_thresh=4)
        ch, cw = rot_arr.shape[:2]
        nw = max(8, int(round(cw * hand_scale)))
        nh = max(8, int(round(ch * hand_scale)))
        resized = np.array(
            Image.fromarray(rot_arr, mode="RGBA").resize((nw, nh), Image.Resampling.LANCZOS),
            dtype=np.uint8,
        )
        # Gently soften the top 3px wrist edge so cuffs blend cleanly against collar/hair on both dark & light themes
        top_fade_rows = min(4, nh)
        for ry in range(top_fade_rows):
            f = 0.62 + 0.38 * (ry / max(1, top_fade_rows - 1))
            resized[ry, :, 3] = np.clip(np.round(resized[ry, :, 3].astype(np.float32) * f), 0, 255).astype(np.uint8)
        ox = int(round(cx - nw * 0.5))
        oy = int(round(bottom_y - nh))
        hands_canvas = alpha_composite_over(hands_canvas, resized, ox, oy)

    # Bake restrained physical contact shadow underneath palms & fingertips (falling strictly on y >= 309)
    yy, _ = np.mgrid[0:384, 0:512].astype(np.float32)
    alpha_h = hands_canvas[..., 3].astype(np.float32) / 255.0

    def _shift_y(arr: np.ndarray, dy: int) -> np.ndarray:
        out_s = np.zeros_like(arr)
        if dy >= 0:
            out_s[dy:, :] = arr[: arr.shape[0] - dy, :]
        else:
            out_s[: arr.shape[0] + dy, :] = arr[-dy:, :]
        return out_s

    rim_bite_mask = np.clip((yy - 308.0) / 3.0, 0.0, 1.0) * np.clip((332.0 - yy) / 14.0, 0.25, 1.0)
    rim_ao = _gaussian_blur_f32(_shift_y(alpha_h, 2), 1.8) * rim_bite_mask * 0.48
    drop_mask = np.clip((yy - 310.0) / 3.5, 0.0, 1.0) * np.clip((350.0 - yy) / 8.0, 0.0, 1.0)
    drop = _gaussian_blur_f32(_shift_y(alpha_h, 4), 4.2) * drop_mask * 0.26
    shadow_a = np.clip(1.0 - (1.0 - rim_ao) * (1.0 - drop), 0.0, 0.58)
    shadow_a = np.where(shadow_a < 0.012, 0.0, shadow_a)

    shadow_layer = np.zeros((384, 512, 4), dtype=np.uint8)
    shadow_layer[..., 0] = 8
    shadow_layer[..., 1] = 13
    shadow_layer[..., 2] = 28
    shadow_layer[..., 3] = np.clip(np.round(shadow_a * 255.0), 0, 255).astype(np.uint8)

    final_canvas = alpha_composite_over(shadow_layer, hands_canvas, 0, 0)

    return {
        "paws_512": edge_pad_rgba(final_canvas, iters=3),
        "legacy_paws_512": edge_pad_rgba(legacy_canvas, iters=3),
        "left_raw": left_trim,
        "right_raw": right_trim,
    }


def _affine_resample_rgba(
    rgba: np.ndarray,
    out_size: tuple[int, int],
    *,
    src_anchor: tuple[float, float],
    dst_anchor: tuple[float, float],
    scale: float,
) -> np.ndarray:
    """Exact sub-pixel affine resampling mapping src_anchor -> dst_anchor at exact `scale`."""
    inv_s = 1.0 / max(scale, 1e-6)
    cx = src_anchor[0] - dst_anchor[0] * inv_s
    cy = src_anchor[1] - dst_anchor[1] * inv_s
    pil = Image.fromarray(rgba, mode="RGBA")
    warped = pil.transform(
        out_size,
        Image.Transform.AFFINE,
        (inv_s, 0.0, cx, 0.0, inv_s, cy),
        resample=Image.Resampling.BICUBIC,
    )
    return np.array(warped, dtype=np.uint8)


def build_knight_peeking_ledge_split(ledge_rgb: np.ndarray) -> dict[str, Any]:
    """One-master two-segment split for seamless arms-behind-rim + half-fingers-in-front-of-rim.

    From saber_knight_peeking_ledge_master.png (1152x864):
      - Straight invisible ledge line sits at y = 676.5, centered at x = 578.0.
      - Maps ledge_y = 676.5 -> rim_y = 311.0 and center_x = 578.0 -> x = 256.0 in 512x384 space
        at exact golden scale s_master = 0.562 (zero rounding drift via continuous affine transform).
      - Segment A (`peeking_torso`, z=6 behind composer rim, packed into saber-knight-rig-atlas.webp):
          Full connected collar + star brooch + shoulders + navy-gold capelet + white-gold knight
          sleeves + black-gold fingerless glove backs, cleanly stripped of head & hair tips, with
          a soft warm neck cushion tucked behind the live 5-layer chin and a 3.4px safety skirt
          extending below y=311 (to y=314.4) behind z=8 composer border to eliminate sub-pixel seams.
      - Segment B (`saber-mascot-paws.webp`, z=10 in front of composer rim, 512x384):
          Strictly ONLY the curved front half-fingertips (plus 1-2px fingerless rim lip) crossing
          y >= 309, with zero cuff/sleeve/glove-back/chest leakage and a restrained contact shadow
          strictly beneath y >= 311.
    """
    h, w, _ = ledge_rgb.shape
    assert (w, h) == (1152, 864), f"Expected 1152x864 peeking ledge master, got {(w, h)}"

    # 1. Lossless exterior Color Unmixing (strictly protects interior white sleeves/shoulders!)
    master_rgba = unmix_white_background(
        ledge_rgb,
        extra_bg_seeds=PEEKING_LEDGE_EXTRA_BG_SEEDS,
        white_tol=10,
        chroma_tol=8,
        band_width=3,
    )

    ledge_y = 676.5
    center_x = 578.0
    rim_y = 311.0
    s_master = 0.562
    head_scale = 0.564
    canon_neck_pivot = (516.0, 452.0)
    neck_pivot_512 = (256.0, 215.5)

    # 2. Segment A: Clean behind-rim torso + full arms + glove backs (`peeking_torso`)
    torso_keep_poly = [
        (344, 686),
        (344, 658),
        (416, 588),
        (432, 569),
        (446, 569),
        (458, 553),
        (468, 538),
        (478, 530),
        (496, 527),
        (514, 526),
        (525, 525),
        (522, 513),
        (518, 501),
        (538, 497),
        (557, 496),
        (557, 488),
        (607, 487),
        (608, 494),
        (622, 494),
        (637, 497),
        (632, 512),
        (628, 524),
        (648, 527),
        (668, 529),
        (684, 536),
        (696, 550),
        (707, 568),
        (724, 569),
        (742, 588),
        (812, 658),
        (812, 686),
    ]
    tmask = _poly_mask((h, w), torso_keep_poly).astype(np.float32)
    tmask_soft = _gaussian_blur_f32(tmask, 0.65)

    torso_full = master_rgba.copy()
    torso_full[..., 3] = np.clip(
        np.round(torso_full[..., 3].astype(np.float32) * tmask_soft),
        0,
        255,
    ).astype(np.uint8)

    # Cleanly remove the static master's dark chin-outline arc (my=494..502 inside x=566..606)
    # and smoothly extend warm porcelain neck skin upward to y=489 behind the live 5-layer head so
    # tilting +/-3.5deg or upward cheer-nodding NEVER exposes a dark double-chin line or collar gap!
    neck_sample = master_rgba[503:509, 569:600, :3].astype(np.float32)
    neck_skin_col = np.median(neck_sample.reshape(-1, 3), axis=0)
    neck_shadow_col = np.clip(neck_skin_col * np.array([0.96, 0.93, 0.94], dtype=np.float32), 0, 255)
    for ny in range(489, 504):
        # Smooth upward alpha taper at the top 3px of the hidden neck cushion
        t_top = np.clip((ny - 488.5) / 3.0, 0.0, 1.0)
        # Subtle soft under-chin gradient from top (slightly cooler shadow) down to real neck at y=503
        grad_t = np.clip((ny - 494.0) / 9.0, 0.0, 1.0)
        target_col = neck_shadow_col * (1.0 - grad_t) + neck_skin_col * grad_t
        # Taper replacement off smoothly at y=501..503 so lower real neck shading blends seamlessly
        y_replace_w = 1.0 if ny <= 500 else np.clip((503.5 - ny) / 3.0, 0.0, 1.0)
        for nx in range(565, 608):
            # Stay strictly inside the vertical navy collar walls (left wall x<=564, right wall x>=608)
            t_side = np.clip((nx - 565.0) / 1.8, 0.0, 1.0) * np.clip((607.2 - nx) / 1.8, 0.0, 1.0)
            pad_a = t_top * t_side
            if pad_a <= 0.01:
                continue
            cur_r, cur_g, cur_b, cur_a = torso_full[ny, nx].astype(np.float32)
            # Detect static dark chin outline / bright master face skin inside the neck opening
            is_collar_wall = (nx <= 566 or nx >= 606) and cur_b > cur_r + 6.0 and cur_r < 85.0
            if is_collar_wall:
                continue
            blend = pad_a * y_replace_w
            if ny <= 496:
                blend = pad_a
            new_rgb = target_col * blend + np.array([cur_r, cur_g, cur_b]) * (1.0 - blend)
            new_a = max(cur_a, pad_a * 255.0)
            torso_full[ny, nx, :3] = np.clip(np.round(new_rgb), 0, 255).astype(np.uint8)
            torso_full[ny, nx, 3] = np.clip(np.round(new_a), 0, 255).astype(np.uint8)

    # Extend ledge bottom (y = 675 -> 682, ~3.4px in 512 space) downward behind z=8 composer rim
    # so sub-pixel rounding on desktop / hero / mobile never leaks a hairline gap under the arms!
    torso_full[677:, :, 3] = 0
    src_row = torso_full[675, :, :].copy()
    valid_cols = src_row[:, 3] > 80
    for dy, alpha_mul in ((1, 1.0), (2, 1.0), (3, 1.0), (4, 1.0), (5, 0.96), (6, 0.72), (7, 0.30)):
        ry = 675 + dy
        if ry >= h:
            break
        ext_row = src_row.copy()
        ext_row[:, 3] = np.where(
            valid_cols,
            np.clip(np.round(ext_row[:, 3].astype(np.float32) * alpha_mul), 0, 255).astype(np.uint8),
            0,
        )
        torso_full[ry, :, :] = ext_row

    torso_sprite, (tx0, ty0, tw, th) = tight_crop_rgba(torso_full, pad=4, alpha_thresh=4)
    dst512 = {
        "x": round(256.0 + (tx0 - center_x) * s_master, 2),
        "y": round(rim_y + (ty0 - ledge_y) * s_master, 2),
        "w": round(tw * s_master, 2),
        "h": round(th * s_master, 2),
    }

    peeking_torso_512 = _affine_resample_rgba(
        torso_full,
        (512, 384),
        src_anchor=(center_x, ledge_y),
        dst_anchor=(256.0, rim_y),
        scale=s_master,
    )
    peeking_torso_512 = edge_pad_rgba(peeking_torso_512, iters=3)

    # 3. Segment B: Strictly front half-fingertips ONLY (`saber-mascot-paws.webp`, 512x384)
    # Cut tightly around ONLY the left & right curved fingertips in high-res 1152x864 master space
    # FIRST (excluding outer black fingerless-glove side flaps mx<501 / mx>650 and inner navy chest
    # corners mx=554..597!) and warp with the EXACT same affine transform as peeking_torso so
    # behind-rim arms & front half-fingers share 0.00px registration with ZERO black side whiskers!
    left_fingers_poly_master = [
        (504, 675),
        (514, 672),
        (548, 672),
        (553, 676),
        (555, 688),
        (544, 700),
        (522, 700),
        (509, 695),
        (500, 681),
    ]
    right_fingers_poly_master = [
        (598, 676),
        (604, 672),
        (638, 672),
        (648, 675),
        (652, 681),
        (642, 695),
        (628, 700),
        (606, 700),
        (596, 688),
    ]
    fmask_master = np.maximum(
        _poly_mask((h, w), left_fingers_poly_master).astype(np.float32),
        _poly_mask((h, w), right_fingers_poly_master).astype(np.float32),
    )
    fmask_master_soft = _gaussian_blur_f32(fmask_master, 0.75)

    fingers_master = master_rgba.copy()
    fingers_master[..., 3] = np.clip(
        np.round(fingers_master[..., 3].astype(np.float32) * fmask_master_soft),
        0,
        255,
    ).astype(np.uint8)

    master_512 = _affine_resample_rgba(
        master_rgba,
        (512, 384),
        src_anchor=(center_x, ledge_y),
        dst_anchor=(256.0, rim_y),
        scale=s_master,
    )
    fingers_512 = _affine_resample_rgba(
        fingers_master,
        (512, 384),
        src_anchor=(center_x, ledge_y),
        dst_anchor=(256.0, rim_y),
        scale=s_master,
    )

    yy, xx = np.mgrid[0:384, 0:512].astype(np.float32)
    # Soft vertical entry right across y=309.0..310.7 so only the curved front half-fingertips
    # (+ 1-2px fingertip knuckle transition) cross over rim_y=311; strictly 0 alpha above y=308!
    y_core_mask = np.clip((yy - 309.0) / 1.7, 0.0, 1.0)
    y_core_mask = np.where(yy < 308.5, 0.0, y_core_mask)

    fingers_512[..., 3] = np.clip(
        np.round(fingers_512[..., 3].astype(np.float32) * y_core_mask),
        0,
        255,
    ).astype(np.uint8)
    # Remove any faint isolated <6 alpha speckles
    fingers_512[..., 3] = np.where(fingers_512[..., 3] < 6, 0, fingers_512[..., 3])

    # Bake restrained, crisp contact shadow strictly beneath the fingertips (y >= 311)
    alpha_f = fingers_512[..., 3].astype(np.float32) / 255.0

    def _shift_y(arr: np.ndarray, dy: int) -> np.ndarray:
        out_s = np.zeros_like(arr)
        if dy >= 0:
            out_s[dy:, :] = arr[: arr.shape[0] - dy, :]
        else:
            out_s[: arr.shape[0] + dy, :] = arr[-dy:, :]
        return out_s

    rim_ao_mask = np.clip((yy - 310.5) / 1.5, 0.0, 1.0) * np.clip((332.0 - yy) / 8.0, 0.0, 1.0)
    rim_ao = _gaussian_blur_f32(_shift_y(alpha_f, 2), 1.6) * rim_ao_mask * 0.42
    drop_mask = np.clip((yy - 311.0) / 2.0, 0.0, 1.0) * np.clip((336.0 - yy) / 6.0, 0.0, 1.0)
    drop = _gaussian_blur_f32(_shift_y(alpha_f, 3), 3.4) * drop_mask * 0.22
    shadow_a = np.clip(1.0 - (1.0 - rim_ao) * (1.0 - drop), 0.0, 0.48)
    shadow_a = np.where((yy < 310.5) | (shadow_a < 0.014), 0.0, shadow_a)

    shadow_layer = np.zeros((384, 512, 4), dtype=np.uint8)
    shadow_layer[..., 0] = 8
    shadow_layer[..., 1] = 14
    shadow_layer[..., 2] = 30
    shadow_layer[..., 3] = np.clip(np.round(shadow_a * 255.0), 0, 255).astype(np.uint8)

    paws_final = alpha_composite_over(shadow_layer, fingers_512, 0, 0)
    paws_final = edge_pad_rgba(paws_final, iters=3)

    fy_all, fx_all = np.where(fingers_512[..., 3] > 20)
    lf_xs = np.where(fingers_512[:, :256, 3] > 20)[1]
    rf_xs = np.where(fingers_512[:, 256:, 3] > 20)[1] + 256

    spec_meta: dict[str, Any] = {
        "atlas": "knight_rig",
        "sprite": "peeking_torso",
        "canvasSize": [512, 384],
        "rimY": int(rim_y),
        "masterScale": s_master,
        "masterLedgeY": ledge_y,
        "masterCenterX": center_x,
        "dst512": dst512,
        "neckPivot512": [neck_pivot_512[0], neck_pivot_512[1]],
        "headAlign": {
            "scale": head_scale,
            "canonNeckPivot": [canon_neck_pivot[0], canon_neck_pivot[1]],
            "offsetX512": 0.0,
            "offsetY512": 0.0,
            "maxHeadTiltDeg": 3.5,
            "headClipPolyCanon": [[int(px), int(py)] for px, py in PEEKING_HEAD_CLIP_POLY_CANON],
        },
        "pawsBounds512": {
            "minY": int(fy_all.min()) if len(fy_all) else 309,
            "maxY": int(fy_all.max()) if len(fy_all) else 323,
            "leftX": [int(lf_xs.min()), int(lf_xs.max())] if len(lf_xs) else [202, 247],
            "rightX": [int(rf_xs.min()), int(rf_xs.max())] if len(rf_xs) else [265, 310],
        },
    }

    return {
        "master_rgba": master_rgba,
        "master_512": edge_pad_rgba(master_512, iters=3),
        "peeking_torso_sprite": torso_sprite,
        "peeking_torso_dst512_rect": (
            int(round(dst512["x"])),
            int(round(dst512["y"])),
            int(round(dst512["w"])),
            int(round(dst512["h"])),
        ),
        "peeking_torso_512": peeking_torso_512,
        "paws_512": paws_final,
        "fingers_only_512": edge_pad_rgba(fingers_512, iters=3),
        "spec_meta": spec_meta,
    }


# ---------------------------------------------------------------------------
# 4 2D Master-Art Peeking Mascot Sprites (512x384, replaces legacy 3D heads)
# ---------------------------------------------------------------------------

def _compose_peeking_with_torso_512(
    decomposed: dict[str, Any],
    peeking_ledge: dict[str, Any],
    *,
    blink: float = 0.0,
    smile_eyes: bool = False,
    gaze_x: float = 0.0,
    gaze_y: float = 0.0,
    mouth: str = "mouth_0",
    brow: str = "brow_normal",
    blush_alpha: float = 0.22,
    sparkle_alpha: float = 0.0,
    ahoge_deg: float = 0.0,
    head_tilt_deg: float = 0.0,
    head_dx_512: float = 0.0,
    head_dy_512: float = 0.0,
) -> np.ndarray:
    """Compose exact 512x384 peeking Saber matching PeekingFace2D:
      z=10 ribbon_tails (pivoted around neck) ->
      z=15 peeking_torso (0.00px locked to rim_y=311!) ->
      z=20..45 5-layer live head (clipped cleanly above old collar, pivoted around neckPivot512).
    """
    meta = peeking_ledge["spec_meta"]
    ha = meta["headAlign"]
    head_scale = float(ha["scale"])
    c_nx, c_ny = float(ha["canonNeckPivot"][0]), float(ha["canonNeckPivot"][1])
    nx512, ny512 = float(meta["neckPivot512"][0]) + head_dx_512, float(meta["neckPivot512"][1]) + head_dy_512

    sprites = decomposed["sprites"]

    # 1. Back ribbon_tails in 1024 canonical space -> transformed around neckPivot
    rb_canvas = np.zeros((1024, 1024, 4), dtype=np.uint8)
    rb_img, (rx, ry, _, _) = sprites["ribbon_tails"]
    rb_canvas = alpha_composite_over(rb_canvas, rb_img, rx, ry)
    if abs(head_tilt_deg) > 0.05:
        rb_pil = Image.fromarray(rb_canvas, mode="RGBA").rotate(
            -head_tilt_deg, resample=Image.Resampling.BICUBIC, center=(c_nx, c_ny)
        )
        rb_canvas = np.array(rb_pil, dtype=np.uint8)
    rb_512 = _affine_resample_rgba(
        rb_canvas,
        (512, 384),
        src_anchor=(c_nx, c_ny),
        dst_anchor=(nx512, ny512),
        scale=head_scale,
    )

    # 2. 5-layer head (excluding ribbon_tails, with optional rotated ahoge), clipped to remove old standing collar
    face_no_rb = render_face_5stack(
        decomposed,
        blink=blink,
        smile_eyes=smile_eyes,
        gaze_x=gaze_x,
        gaze_y=gaze_y,
        mouth=mouth,
        brow=brow,
        blush_alpha=blush_alpha,
        sparkle_alpha=sparkle_alpha,
        include_ahoge_ribbon=False,
    )
    ah_img, (ax, ay, _, _) = sprites["ahoge"]
    if abs(ahoge_deg) > 0.05:
        ah_full = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
        ah_full.paste(Image.fromarray(ah_img, mode="RGBA"), (ax, ay))
        ah_rot = ah_full.rotate(-ahoge_deg, resample=Image.Resampling.BICUBIC, center=(506.0, 134.0))
        face_no_rb = alpha_composite_over(face_no_rb, np.array(ah_rot, dtype=np.uint8), 0, 0)
    else:
        face_no_rb = alpha_composite_over(face_no_rb, ah_img, ax, ay)

    hmask = _poly_mask((1024, 1024), list(PEEKING_HEAD_CLIP_POLY_CANON)).astype(np.float32)
    hmask_soft = _gaussian_blur_f32(hmask, 0.70)
    face_no_rb[..., 3] = np.clip(
        np.round(face_no_rb[..., 3].astype(np.float32) * hmask_soft),
        0,
        255,
    ).astype(np.uint8)

    if abs(head_tilt_deg) > 0.05:
        face_pil = Image.fromarray(face_no_rb, mode="RGBA").rotate(
            -head_tilt_deg, resample=Image.Resampling.BICUBIC, center=(c_nx, c_ny)
        )
        face_no_rb = np.array(face_pil, dtype=np.uint8)

    head_512 = _affine_resample_rgba(
        face_no_rb,
        (512, 384),
        src_anchor=(c_nx, c_ny),
        dst_anchor=(nx512, ny512),
        scale=head_scale,
    )

    # 3. Composite z=10 ribbon -> z=15 locked peeking_torso -> z=20..45 head
    out = np.zeros((384, 512, 4), dtype=np.uint8)
    out = alpha_composite_over(out, rb_512, 0, 0)
    out = alpha_composite_over(out, peeking_ledge["peeking_torso_512"], 0, 0)
    out = alpha_composite_over(out, head_512, 0, 0)
    return edge_pad_rgba(out, iters=3)


def build_knight_mascots(
    decomposed: dict[str, Any],
    *,
    peeking_ledge: dict[str, Any] | None = None,
) -> dict[str, np.ndarray]:
    """Compose 4 crisp 512x384 peeking 2D Saber Knight portraits aligned to composer rim & paws.

    When `peeking_ledge` is provided, composes the locked full-arms peeking torso (`peeking_torso`)
    together with the 5-layer live head (4 expressions) so static fallbacks, mobile, hero, and
    /saber-showcase mini composer match the 60fps PeekingFace2D Canvas 100% pixel-for-pixel.
    """
    specs = {
        "saber-mascot-knight.webp": dict(
            blink=0.0, smile_eyes=False, gaze_x=0.0, gaze_y=0.0,
            mouth="mouth_0", brow="brow_normal", blush_alpha=0.22, sparkle_alpha=0.0,
        ),
        "saber-mascot-knight-blink.webp": dict(
            blink=1.0, smile_eyes=False, gaze_x=0.0, gaze_y=0.0,
            mouth="mouth_0", brow="brow_normal", blush_alpha=0.26, sparkle_alpha=0.0,
        ),
        "saber-mascot-knight-happy.webp": dict(
            blink=0.0, smile_eyes=True, gaze_x=0.0, gaze_y=0.0,
            mouth="mouth_4", brow="brow_happy", blush_alpha=0.78, sparkle_alpha=0.0,
        ),
        "saber-mascot-knight-thinking.webp": dict(
            blink=0.0, smile_eyes=False, gaze_x=0.82, gaze_y=-0.42,
            mouth="mouth_5", brow="brow_sad", blush_alpha=0.14, sparkle_alpha=0.92,
        ),
    }

    out: dict[str, np.ndarray] = {}
    if peeking_ledge is not None:
        for fname, kwargs in specs.items():
            out[fname] = _compose_peeking_with_torso_512(decomposed, peeking_ledge, **kwargs)
        return out

    crop_box = (148, 64, 868, 604)  # 720x540 (exact 4:3 legacy fallback)
    yy, xx = np.mgrid[0:384, 0:512].astype(np.float32)
    bot_fade = np.clip((362.0 - yy) / 30.0, 0.0, 1.0)
    lower_y_t = np.clip((yy - 302.0) / 26.0, 0.0, 1.0)
    cape_side_keep = (
        np.clip((xx - 122.0) / 38.0, 0.0, 1.0)
        * np.clip((390.0 - xx) / 38.0, 0.0, 1.0)
    )
    torso_mask = bot_fade * (1.0 - lower_y_t * (1.0 - cape_side_keep))

    for fname, kwargs in specs.items():
        full = render_face_5stack(decomposed, **kwargs)
        x0, y0, x1, y1 = crop_box
        sub = full[y0:y1, x0:x1]
        pil = Image.fromarray(sub, mode="RGBA").resize((512, 384), Image.Resampling.LANCZOS)
        arr = np.array(pil, dtype=np.uint8)
        arr[..., 3] = np.clip(np.round(arr[..., 3].astype(np.float32) * torso_mask), 0, 255).astype(np.uint8)
        out[fname] = edge_pad_rgba(arr, iters=3)

    return out


# ---------------------------------------------------------------------------
# WebP encoding (strictly EXIF/XMP-free + budget-enforced)
# ---------------------------------------------------------------------------

def has_webp_exif_or_xmp(raw: bytes) -> bool:
    """Verify RIFF WebP contains zero EXIF or XMP metadata chunks."""
    if len(raw) < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
        return True
    pos = 12
    total = len(raw)
    while pos + 8 <= total:
        fourcc = raw[pos : pos + 4]
        chunk_size = int.from_bytes(raw[pos + 4 : pos + 8], "little")
        if fourcc in {b"EXIF", b"XMP "}:
            return True
        step = chunk_size + (chunk_size & 1)
        if step < 0 or pos + 8 + step <= pos:
            break
        pos += 8 + step
    return False


def encode_clean_webp(
    rgba: np.ndarray,
    *,
    max_bytes: int,
    preferred_qualities: tuple[int, ...] = (94, 92, 90, 88, 85, 82, 78, 74),
) -> tuple[bytes, int]:
    """Encode high-sharpness transparent WebP without EXIF/XMP within byte budget."""
    im = Image.fromarray(rgba, mode="RGBA")
    for q in preferred_qualities:
        buf = BytesIO()
        im.save(buf, format="WEBP", lossless=False, quality=q, method=6, exact=True)
        raw = buf.getvalue()
        if len(raw) <= max_bytes and not has_webp_exif_or_xmp(raw):
            return raw, q
    raise RuntimeError(f"Failed to encode WebP under {max_bytes} bytes")


# ---------------------------------------------------------------------------
# Open-semantic Rig JSON builder
# ---------------------------------------------------------------------------

def build_rig_spec(
    knight_rects: dict[str, dict[str, int]],
    knight_decomposed: dict[str, Any],
    poses_rects: dict[str, dict[str, int]],
    poses_decomposed: dict[str, Any],
    penguin_rects: dict[str, dict[str, int]],
    penguin_decomposed: dict[str, Any],
    *,
    actions_rects: dict[str, dict[str, int]] | None = None,
    actions_decomposed: dict[str, Any] | None = None,
    peeking_ledge: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Produce open-semantic UTF-8 rig JSON describing nodes, atlases, 1:1 unified poses, articulated parts & physics."""
    knight_sprites_spec: dict[str, Any] = {}
    for name, rect in sorted(knight_rects.items()):
        _, dst_rect = knight_decomposed["sprites"][name]
        anchor = [0.5, 0.5]
        if name == "ahoge":
            # Lock cowlick root at canonical (506, 134)
            anchor = [
                round((506.0 - dst_rect[0]) / max(dst_rect[2], 1), 4),
                round((134.0 - dst_rect[1]) / max(dst_rect[3], 1), 4),
            ]
        elif name == "ribbon_tails":
            # Lock ribbon root right under bow knot at canonical (676, 264)
            anchor = [
                round((676.0 - dst_rect[0]) / max(dst_rect[2], 1), 4),
                round((264.0 - dst_rect[1]) / max(dst_rect[3], 1), 4),
            ]
        elif name == "body_base":
            # Foot center anchor at canonical (508, 948)
            anchor = [
                round((508.0 - dst_rect[0]) / max(dst_rect[2], 1), 4),
                round((948.0 - dst_rect[1]) / max(dst_rect[3], 1), 4),
            ]
        elif name == "peeking_torso":
            anchor = [0.5, 1.0]
        knight_sprites_spec[name] = {
            "atlas": "knight_rig",
            "src": rect,
            "dst": {"x": int(dst_rect[0]), "y": int(dst_rect[1]), "w": int(dst_rect[2]), "h": int(dst_rect[3])},
            "anchor": anchor,
        }

    pose_penguin_sync: dict[str, dict[str, Any]] = {
        "wave": {
            "mode": "cheer_hop",
            "wingSpeed": 3.4,
            "wingAmpDeg": 32.0,
            "hopAmpPx": 16.0,
            "eyes": "smile",
            "blush": 0.72,
        },
        "read": {
            "mode": "study_lean",
            "wingSpeed": 0.75,
            "wingAmpDeg": 7.0,
            "hopAmpPx": 2.0,
            "tiltDeg": -7.5,
            "eyes": "open",
            "blush": 0.22,
        },
        "sword": {
            "mode": "rally_cheer",
            "wingSpeed": 2.6,
            "wingAmpDeg": 28.0,
            "hopAmpPx": 10.0,
            "eyes": "smile",
            "blush": 0.55,
        },
        "sleep": {
            "mode": "nap_sync",
            "wingSpeed": 0.45,
            "wingAmpDeg": 4.0,
            "hopAmpPx": 0.0,
            "eyes": "blink",
            "blush": 0.30,
        },
        "leap": {
            "mode": "leap_follow",
            "wingSpeed": 2.2,
            "wingAmpDeg": 24.0,
            "hopAmpPx": 18.0,
            "eyes": "smile",
            "blush": 0.45,
        },
        "command": {
            "mode": "salute_relay",
            "wingSpeed": 2.5,
            "wingAmpDeg": 26.0,
            "hopAmpPx": 7.0,
            "eyes": "open",
            "blush": 0.35,
        },
        "note": {
            "mode": "peek_note",
            "wingSpeed": 0.85,
            "wingAmpDeg": 8.0,
            "hopAmpPx": 3.0,
            "tiltDeg": -8.0,
            "eyes": "open",
            "blush": 0.25,
        },
        "guard": {
            "mode": "alert_huddle",
            "wingSpeed": 3.2,
            "wingAmpDeg": 14.0,
            "hopAmpPx": 2.0,
            "crouchScaleY": 0.92,
            "eyes": "open",
            "blush": 0.10,
        },
    }

    poses_bodies = poses_decomposed["poses"]
    poses_parts_map = poses_decomposed.get("parts", {})
    poses_sprites_spec: dict[str, Any] = {}
    for name in ("wave", "read", "sword", "sleep"):
        rect = poses_rects[name]
        _, master_rect = poses_bodies[name]
        cal = compute_pose_calibration(name, master_rect)
        parts_list = []
        for pdef in poses_parts_map.get(name, []):
            pid = pdef["id"]
            parts_list.append({
                **pdef,
                "src": poses_rects[pid],
            })
        poses_sprites_spec[name] = {
            "atlas": "knight_poses",
            "src": rect,
            "anchor": cal["anchor"],
            "stageScale": cal["stageScale"],
            "stageOffset": cal["stageOffset"],
            "metrics": cal["metrics"],
            "parts": parts_list,
            "penguinSync": pose_penguin_sync[name],
        }

    actions_sprites_spec: dict[str, Any] = {}
    if actions_rects and actions_decomposed is not None:
        act_bodies = actions_decomposed["sprites"]
        act_parts_map = actions_decomposed.get("parts", {})
        for name in ("leap", "command", "note", "guard"):
            rect = actions_rects[name]
            _, master_rect = act_bodies[name]
            cal = compute_pose_calibration(name, master_rect)
            parts_list = []
            for pdef in act_parts_map.get(name, []):
                pid = pdef["id"]
                parts_list.append({
                    **pdef,
                    "src": actions_rects[pid],
                })
            actions_sprites_spec[name] = {
                "atlas": "actions",
                "src": rect,
                "anchor": cal["anchor"],
                "stageScale": cal["stageScale"],
                "stageOffset": cal["stageOffset"],
                "metrics": cal["metrics"],
                "parts": parts_list,
                "penguinSync": pose_penguin_sync[name],
            }

    all_poses_spec = {
        **poses_sprites_spec,
        **actions_sprites_spec,
    }

    # Verify mathematical head-size uniformity strictly <= +/-2% across all 9 poses!
    idle_head_h = math.hypot(
        POSE_ANATOMY_MASTER["idle"]["chin"][0] - POSE_ANATOMY_MASTER["idle"]["head_top"][0],
        POSE_ANATOMY_MASTER["idle"]["chin"][1] - POSE_ANATOMY_MASTER["idle"]["head_top"][1],
    )
    for pname, pspec in all_poses_spec.items():
        sh_val = float(pspec["metrics"]["scaledHeadH"])
        err_pct = abs(sh_val - idle_head_h) / max(idle_head_h, 1.0) * 100.0
        if err_pct > 2.0:
            raise RuntimeError(f"Pose '{pname}' scaledHeadH={sh_val:.2f} deviates {err_pct:.2f}% from idle {idle_head_h:.2f}")

    peng_pivots = penguin_decomposed["pivots"]
    penguin_sprites_spec: dict[str, Any] = {}
    for name, rect in sorted(penguin_rects.items()):
        _, dst_rect = penguin_decomposed["sprites"][name]
        anchor = [0.5, 0.5]
        if name == "penguin_wing_left":
            px, py = peng_pivots["left_wing"]
            anchor = [
                round((px - dst_rect[0]) / max(dst_rect[2], 1), 4),
                round((py - dst_rect[1]) / max(dst_rect[3], 1), 4),
            ]
        elif name == "penguin_wing_right":
            px, py = peng_pivots["right_wing"]
            anchor = [
                round((px - dst_rect[0]) / max(dst_rect[2], 1), 4),
                round((py - dst_rect[1]) / max(dst_rect[3], 1), 4),
            ]
        elif name == "penguin_body":
            anchor = [
                round((508.0 - dst_rect[0]) / max(dst_rect[2], 1), 4),
                round((864.0 - dst_rect[1]) / max(dst_rect[3], 1), 4),
            ]
        penguin_sprites_spec[name] = {
            "atlas": "penguin_rig",
            "src": rect,
            "dst": {"x": int(dst_rect[0]), "y": int(dst_rect[1]), "w": int(dst_rect[2]), "h": int(dst_rect[3])},
            "anchor": anchor,
        }

    atlases_spec: dict[str, Any] = {
        "knight_rig": {
            "web_url": "/brand/saber-knight-rig-atlas.webp",
            "width": 1280,
            "height": 1280,
            "premultipliedAlpha": False,
        },
        "knight_poses": {
            "web_url": "/brand/saber-knight-poses-atlas.webp",
            "width": 1024,
            "height": 1024,
            "premultipliedAlpha": False,
        },
        "penguin_rig": {
            "web_url": "/brand/saber-penguin-rig-atlas.webp",
            "width": 1024,
            "height": 768,
            "premultipliedAlpha": False,
        },
    }
    if actions_rects:
        atlases_spec["actions"] = {
            "web_url": "/brand/saber-knight-actions-atlas.webp",
            "width": 1024,
            "height": 1024,
            "premultipliedAlpha": False,
        }

    spec_out: dict[str, Any] = {
        "schema": "avalon.saber.25d.rig/v1",
        "version": "1.3.0",
        "character": "Celestial Knight Saber",
        "license": DEFAULT_LICENSE,
        "coordinateSpace": {
            "width": 1024,
            "height": 1024,
            "origin": "top-left",
            "footBaseY": 948,
            "centerX": 508,
            "targetHeadH": round(idle_head_h, 2),
            "groundLineY": GROUND_LINE_Y_PX,
        },
        "atlases": atlases_spec,
        "facialStack": {
            "order": [
                "L1_clean_face_on_body_base",
                "L1b_blush_overlay",
                "L2_eye_white_mask",
                "L3_iris_and_sparkle_masked_by_L2",
                "L4_eyelid_lashes_and_mouth",
                "L5_front_bangs_overlay",
                "L5b_translucent_brows_over_bangs",
            ],
            "eyes": knight_decomposed["eye_geometry"],
            "mouths": ["mouth_0", "mouth_1", "mouth_2", "mouth_3", "mouth_4", "mouth_5"],
            "brows": ["brow_normal", "brow_happy", "brow_angry", "brow_sad"],
            "mouthAnchor": [515.0, 416.0],
        },
        "nodes": [
            {"id": "root", "parent": None, "pivot": [508.0, 948.0], "zOrder": 0},
            {"id": "ribbon_tails", "parent": "head", "sprite": "ribbon_tails", "pivot": [676.0, 264.0], "zOrder": 10, "physics": {"stiffness": 22.0, "damping": 4.2, "windWeight": 1.0, "maxAngleDeg": 16.0}},
            {"id": "body_base", "parent": "root", "sprite": "body_base", "pivot": [508.0, 948.0], "zOrder": 20},
            {"id": "head", "parent": "body_base", "pivot": [508.0, 456.0], "zOrder": 25},
            {"id": "blush", "parent": "head", "sprite": "blush_overlay", "pivot": [508.0, 404.0], "zOrder": 28},
            {"id": "eye_left", "parent": "head", "sclera": "eye_white_left", "iris": "iris_left", "eyelid": "eyelid_left", "eyelidSkin": "eyelid_skin_left", "closed": "eye_closed_left", "smile": "eye_closed_smile_left", "zOrder": 30},
            {"id": "eye_right", "parent": "head", "sclera": "eye_white_right", "iris": "iris_right", "eyelid": "eyelid_right", "eyelidSkin": "eyelid_skin_right", "closed": "eye_closed_right", "smile": "eye_closed_smile_right", "zOrder": 31},
            {"id": "mouth", "parent": "head", "sprite": "mouth_0", "pivot": [515.0, 416.0], "zOrder": 34},
            {"id": "front_bangs", "parent": "head", "sprite": "front_bangs_overlay", "pivot": [508.0, 286.0], "zOrder": 40},
            {"id": "brows", "parent": "head", "sprite": "brow_normal", "pivot": [504.0, 308.0], "zOrder": 42},
            {"id": "ahoge", "parent": "head", "sprite": "ahoge", "pivot": [506.0, 134.0], "zOrder": 45, "physics": {"stiffness": 48.0, "damping": 5.0, "windWeight": 0.9, "maxAngleDeg": 22.0}},
        ],
        "softBodyZones": {
            "head": {"bounds": [260, 115, 720, 462], "pivot": [508, 456], "breatheAmp": 1.0, "swayWeight": 0.45},
            "hair_left": {"bounds": [260, 220, 412, 468], "pivot": [396, 250], "windWeight": 0.85, "phaseOffset": 0.4},
            "hair_right": {"bounds": [595, 220, 712, 468], "pivot": [618, 250], "windWeight": 0.85, "phaseOffset": 1.1},
            "cape_left": {"bounds": [168, 495, 455, 895], "pivot": [425, 505], "windWeight": 1.15, "phaseOffset": 0.2},
            "cape_right": {"bounds": [560, 495, 838, 895], "pivot": [590, 505], "windWeight": 1.15, "phaseOffset": 1.5},
            "skirt": {"bounds": [340, 590, 665, 752], "pivot": [508, 596], "windWeight": 0.65, "phaseOffset": 0.8},
        },
        "poses": all_poses_spec,
        "sprites": {
            **knight_sprites_spec,
            **all_poses_spec,
        },
        "penguin": {
            "coordinateSpace": {"width": 1024, "height": 1024, "footBaseY": 864, "centerX": 508},
            "companionStageAnchor": {"offsetX": 236, "offsetY": 16, "scale": 0.34},
            "pivots": peng_pivots,
            "nodes": [
                {"id": "penguin_root", "parent": None, "pivot": [508.0, 864.0], "zOrder": 0},
                {"id": "penguin_wing_left", "parent": "penguin_root", "sprite": "penguin_wing_left", "pivot": peng_pivots["left_wing"], "zOrder": 5, "flapRangeDeg": [-22.0, 42.0]},
                {"id": "penguin_wing_right", "parent": "penguin_root", "sprite": "penguin_wing_right", "pivot": peng_pivots["right_wing"], "zOrder": 6, "flapRangeDeg": [-42.0, 22.0]},
                {"id": "penguin_body", "parent": "penguin_root", "sprite": "penguin_body", "pivot": [508.0, 864.0], "zOrder": 10},
                {"id": "penguin_blush", "parent": "penguin_body", "sprite": "penguin_blush_overlay", "pivot": [508.0, 476.0], "zOrder": 15},
                {"id": "penguin_eyes", "parent": "penguin_body", "smile": "penguin_eyes_smile", "blink": "penguin_eyes_blink", "zOrder": 20},
            ],
            "sprites": penguin_sprites_spec,
        },
    }
    if peeking_ledge is not None and "peeking_torso" in knight_rects:
        meta = dict(peeking_ledge["spec_meta"])
        meta["src"] = knight_rects["peeking_torso"]
        # Expose neckPivot alias alongside neckPivot512 for unambiguous open-semantic schema readability
        meta["neckPivot"] = list(meta["neckPivot512"])
        spec_out["peekingTorso"] = meta
    return spec_out


# ---------------------------------------------------------------------------
# 4 High-Resolution Dual-Background Verification Audit Sheets (outside repo)
# ---------------------------------------------------------------------------

def _compose_on_bg(rgba: np.ndarray, bg_rgb: tuple[int, int, int]) -> Image.Image:
    h, w, _ = rgba.shape
    bg = np.zeros((h, w, 4), dtype=np.uint8)
    bg[..., 0] = bg_rgb[0]
    bg[..., 1] = bg_rgb[1]
    bg[..., 2] = bg_rgb[2]
    bg[..., 3] = 255
    comp = alpha_composite_over(bg, rgba, 0, 0)
    return Image.fromarray(comp[..., :3], mode="RGB")


def _compute_pose_dest_rect_py(spec: dict[str, Any], pose_key: str, p_sp: dict[str, Any]) -> dict[str, float]:
    """Exact Python twin of starlight-rig.js computePoseDestRect for audit verification."""
    pw = float(p_sp["src"]["w"]) * float(p_sp["stageScale"])
    ph = float(p_sp["src"]["h"]) * float(p_sp["stageScale"])
    anchor = p_sp.get("anchor", [0.5, 0.94])
    off = p_sp.get("stageOffset", [0.0, 0.0])
    cs = spec["coordinateSpace"]
    foot_x = float(cs["centerX"]) + float(off[0])
    foot_y = float(cs["footBaseY"]) + float(off[1])
    x = foot_x - pw * float(anchor[0])
    y = foot_y - ph * float(anchor[1])
    max_bottom = 956.0 if pose_key == "sleep" else 968.0
    if y + ph > max_bottom:
        y -= (y + ph - max_bottom)
    min_top = 8.0 if pose_key == "leap" else 24.0
    if y < min_top:
        y = min_top
    return {"x": x, "y": y, "w": pw, "h": ph, "footX": foot_x, "footY": y + ph * float(anchor[1])}


def _composite_pose_with_parts(
    body_rgba: np.ndarray,
    parts_defs: list[dict[str, Any]],
    part_imgs: dict[str, np.ndarray],
    transforms: dict[str, dict[str, float]] | None = None,
) -> np.ndarray:
    """Composite a pose body with its articulated parts at specified rotation/translation/scale/opacity."""
    h, w, _ = body_rgba.shape
    pad = 48
    cw, ch = w + pad * 2, h + pad * 2
    canvas = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    transforms = transforms or {}

    def _draw_part(pdef: dict[str, Any]) -> None:
        pid = pdef["id"]
        p_arr = part_imgs.get(pid)
        if p_arr is None:
            return
        xf = transforms.get(pid, {})
        opacity = float(xf.get("opacity", 1.0))
        if opacity <= 0.01:
            return
        angle_deg = float(xf.get("angleDeg", 0.0))
        dx = float(xf.get("dx", 0.0))
        dy = float(xf.get("dy", 0.0))
        sc = float(xf.get("scale", 1.0))
        ld = pdef["localDst"]
        pvx, pvy = float(pdef["pivotLocal"][0]) + pad, float(pdef["pivotLocal"][1]) + pad
        p_mod = p_arr.copy()
        if opacity < 0.999:
            p_mod[..., 3] = np.clip(np.round(p_mod[..., 3].astype(np.float32) * opacity), 0, 255).astype(np.uint8)
        tmp = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        tmp.paste(Image.fromarray(p_mod, mode="RGBA"), (int(ld["x"]) + pad, int(ld["y"]) + pad))
        if abs(sc - 1.0) > 1e-3:
            nw = max(2, int(round(cw * sc)))
            nh = max(2, int(round(ch * sc)))
            scaled = tmp.resize((nw, nh), Image.Resampling.BICUBIC)
            tmp2 = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
            ox = int(round(pvx - pvx * sc))
            oy = int(round(pvy - pvy * sc))
            tmp2.paste(scaled, (ox, oy))
            tmp = tmp2
        if abs(angle_deg) > 1e-3:
            # PIL rotate is CCW for positive degrees; canvas/CSS rotate is CW for positive degrees -> negate!
            tmp = tmp.rotate(-angle_deg, resample=Image.Resampling.BICUBIC, center=(pvx, pvy))
        if abs(dx) > 1e-3 or abs(dy) > 1e-3:
            tmp3 = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
            tmp3.paste(tmp, (int(round(dx)), int(round(dy))))
            tmp = tmp3
        canvas.alpha_composite(tmp)

    behind = [p for p in parts_defs if p.get("zOrder", 10) < 0]
    front = [p for p in parts_defs if p.get("zOrder", 10) >= 0]
    for p in sorted(behind, key=lambda it: it.get("zOrder", 0)):
        _draw_part(p)
    canvas.alpha_composite(Image.fromarray(body_rgba, mode="RGBA"), (pad, pad))
    for p in sorted(front, key=lambda it: it.get("zOrder", 0)):
        _draw_part(p)
    out_arr = np.array(canvas, dtype=np.uint8)
    return out_arr[pad : pad + h, pad : pad + w]


def generate_audit_sheets(
    audit_dir: Path,
    front_rgb: np.ndarray,
    knight_decomposed: dict[str, Any],
    poses_decomposed: dict[str, Any],
    penguin_decomposed: dict[str, Any],
    mascots: dict[str, np.ndarray],
    *,
    paws_rgba: np.ndarray | None = None,
    legacy_paws_rgba: np.ndarray | None = None,
    actions_decomposed: dict[str, Any] | None = None,
    rig_spec: dict[str, Any] | None = None,
    peeking_ledge: dict[str, Any] | None = None,
) -> list[Path]:
    """Generate high-resolution 200%/300% dual-background inspection sheets (audit_01 .. audit_08)."""
    audit_dir.mkdir(parents=True, exist_ok=True)
    dark_bg = (11, 16, 32)   # #0b1020
    white_bg = (255, 255, 255)
    outputs: list[Path] = []
    poses_data = poses_decomposed.get("raw_poses", poses_decomposed.get("poses", {}))

    # --- AUDIT 01: Dual-background full body + 200% zoom hair tips / ahoge / cape ---
    full_rgba = knight_decomposed["full_rgba"]
    a1 = Image.new("RGB", (1760, 1080), (24, 28, 42))
    d1 = ImageDraw.Draw(a1)
    d1.text((16, 10), "AUDIT 01 - Dual-BG Cutout & 200% Edge Unmixing (#0b1020 Dark vs #ffffff White)", fill=(240, 244, 255))

    full_dark = _compose_on_bg(full_rgba, dark_bg).resize((480, 480), Image.Resampling.LANCZOS)
    full_light = _compose_on_bg(full_rgba, white_bg).resize((480, 480), Image.Resampling.LANCZOS)
    a1.paste(full_dark, (20, 44))
    a1.paste(full_light, (20, 560))
    d1.text((24, 526), "Full Body on #0b1020", fill=(180, 200, 255))
    d1.text((24, 1044), "Full Body on #ffffff", fill=(220, 225, 240))

    crops_spec = [
        ("Ahoge & Crown 200%", (350, 74, 540, 304)),
        ("Silver Hair Tips & Gaps 200%", (258, 224, 448, 454)),
        ("Starlight Cape & Boots 200%", (168, 636, 358, 866)),
    ]
    for idx, (label, (cx0, cy0, cx1, cy1)) in enumerate(crops_spec):
        sub = full_rgba[cy0:cy1, cx0:cx1]
        z_dark = _compose_on_bg(sub, dark_bg).resize(((cx1 - cx0) * 2, (cy1 - cy0) * 2), Image.Resampling.NEAREST)
        z_light = _compose_on_bg(sub, white_bg).resize(((cx1 - cx0) * 2, (cy1 - cy0) * 2), Image.Resampling.NEAREST)
        px = 530 + idx * 404
        a1.paste(z_dark, (px, 44))
        a1.paste(z_light, (px, 560))
        d1.text((px + 4, 508), f"{label} (#0b1020)", fill=(180, 200, 255))
        d1.text((px + 4, 1026), f"{label} (#ffffff)", fill=(220, 225, 240))

    p1 = audit_dir / "audit_01_dual_bg_edges.png"
    a1.save(p1)
    outputs.append(p1)

    # --- AUDIT 02: 5-Layer Face Stack Breakdown + 6 Live Simulation States (incl. Angry Brow Zero-Ghost Check) ---
    face_box = (368, 256, 648, 456)  # 280x200
    fx0, fy0, fx1, fy1 = face_box
    fw, fh = fx1 - fx0, fy1 - fy0

    a2 = Image.new("RGB", (1780, 740), (20, 24, 38))
    d2 = ImageDraw.Draw(a2)
    d2.text((16, 10), "AUDIT 02 - 5-Layer Facial Stack Breakdown & Live Compositor Simulation (Zero Double-Brow / Zero Double-Iris)", fill=(240, 244, 255))

    sp = knight_decomposed["sprites"]
    ref_im = Image.fromarray(front_rgb[fy0:fy1, fx0:fx1], mode="RGB")
    l1_im = _compose_on_bg(knight_decomposed["body_base_full"][fy0:fy1, fx0:fx1], dark_bg)
    l2_buf = np.zeros((1024, 1024, 4), dtype=np.uint8)
    for k in ("eye_white_left", "eye_white_right"):
        img, (x, y, _, _) = sp[k]
        l2_buf = alpha_composite_over(l2_buf, img, x, y)
    l2_im = _compose_on_bg(l2_buf[fy0:fy1, fx0:fx1], dark_bg)
    l3_buf = np.zeros((1024, 1024, 4), dtype=np.uint8)
    for k in ("iris_left", "iris_right"):
        img, (x, y, _, _) = sp[k]
        l3_buf = alpha_composite_over(l3_buf, img, x, y)
    sp_img = sp["eye_sparkle"][0]
    l3_buf = alpha_composite_over(l3_buf, sp_img, 484, 396)
    l3_im = _compose_on_bg(l3_buf[fy0:fy1, fx0:fx1], dark_bg)
    l4_card = np.zeros((fh, fw, 4), dtype=np.uint8)
    l4_card[..., :3] = [252, 240, 238]
    l4_card[..., 3] = 255
    for k in ("eyelid_left", "eyelid_right", "blush_overlay", "brow_normal"):
        img, (x, y, _, _) = sp[k]
        l4_card = alpha_composite_over(l4_card, img, x - fx0, y - fy0 - 18)
    for mi in range(6):
        m_img = sp[f"mouth_{mi}"][0]
        col_i = mi % 3
        row_i = mi // 3
        l4_card = alpha_composite_over(l4_card, m_img, 24 + col_i * 82, 118 + row_i * 40)
    l4_im = Image.fromarray(l4_card[..., :3], mode="RGB")
    l5_buf = np.zeros((1024, 1024, 4), dtype=np.uint8)
    fb_img, (fbx, fby, _, _) = sp["front_bangs_overlay"]
    l5_buf = alpha_composite_over(l5_buf, fb_img, fbx, fby)
    l5_im = _compose_on_bg(l5_buf[fy0:fy1, fx0:fx1], dark_bg)

    row1 = [
        ("Master Reference", ref_im),
        ("L1 Clean Face (No Eyes/Mouth/Brows)", l1_im),
        ("L2 Eye White Masks", l2_im),
        ("L3 Starlight Irises + Sparkle", l3_im),
        ("L4 Lashes + Blush + 6 Mouths", l4_im),
        ("L5 Front Bangs Overlay (Clean)", l5_im),
    ]
    for i, (lbl, im) in enumerate(row1):
        px = 16 + i * 292
        a2.paste(im, (px, 44))
        d2.text((px + 2, 250), lbl, fill=(210, 224, 255))

    sim_states = [
        ("Sim 1: Normal Open", dict(blink=0.0, mouth="mouth_0", brow="brow_normal", blush_alpha=0.18)),
        ("Sim 2: 50% Half-Blink (0 Ghost)", dict(blink=0.52, mouth="mouth_1", brow="brow_normal", blush_alpha=0.18)),
        ("Sim 3: 100% Full Blink", dict(blink=1.0, mouth="mouth_0", brow="brow_normal", blush_alpha=0.24)),
        ("Sim 4: Extreme Right + Angry Brow", dict(blink=0.0, gaze_x=1.0, gaze_y=-0.25, mouth="mouth_5", brow="brow_angry", sparkle_alpha=0.75)),
        ("Sim 5: Happy Laugh + Blush", dict(blink=0.0, smile_eyes=True, mouth="mouth_4", brow="brow_happy", blush_alpha=0.82)),
    ]
    for i, (lbl, kw) in enumerate(sim_states):
        sim_full = render_face_5stack(knight_decomposed, **kw)
        sim_crop = _compose_on_bg(sim_full[fy0:fy1, fx0:fx1], dark_bg).resize((336, 240), Image.Resampling.LANCZOS)
        px = 16 + i * 350
        a2.paste(sim_crop, (px, 310))
        d2.text((px + 2, 558), lbl, fill=(255, 228, 168))

    # Extra strip along bottom: Ahoge + Ribbon Tails + Right Hair Seam on body_base
    ah_im = _compose_on_bg(sp["ahoge"][0], dark_bg)
    rb_im = _compose_on_bg(sp["ribbon_tails"][0], dark_bg)
    rb_s = rb_im.resize((int(rb_im.width * 124 / rb_im.height), 124), Image.Resampling.LANCZOS)
    seam_sub = knight_decomposed["body_base_full"][240:490, 590:730]
    seam_im = _compose_on_bg(seam_sub, dark_bg).resize((70, 124), Image.Resampling.LANCZOS)
    a2.paste(ah_im, (16, 602))
    a2.paste(rb_s, (220, 602))
    a2.paste(seam_im, (330, 602))
    d2.text((424, 636), "Isolated Physics Parts (z=10 Ribbon Behind z=20 Hair + Clean Right Hair Contour + Ahoge)", fill=(170, 210, 255))

    p2 = audit_dir / "audit_02_face_5stack.png"
    a2.save(p2)
    outputs.append(p2)

    # --- AUDIT 03: 4 Transparent Poses + Articulated Penguin Parts on #0b1020 ---
    a3 = Image.new("RGB", (1760, 960), dark_bg)
    d3 = ImageDraw.Draw(a3)
    d3.text((16, 10), "AUDIT 03 - 4 Transparent Poses (wave / read / sword / sleep) & Articulated Penguin Parts on #0b1020", fill=(240, 244, 255))

    for i, pname in enumerate(("wave", "read", "sword", "sleep")):
        p_img = poses_data[pname][0]
        sc = min(400 / p_img.shape[1], 400 / p_img.shape[0])
        nw, nh = int(round(p_img.shape[1] * sc)), int(round(p_img.shape[0] * sc))
        comp = _compose_on_bg(p_img, dark_bg).resize((nw, nh), Image.Resampling.LANCZOS)
        px = 20 + i * 432 + (400 - nw) // 2
        py = 44 + (400 - nh) // 2
        a3.paste(comp, (px, py))
        d3.text((20 + i * 432, 454), f"Pose: {pname} ({p_img.shape[1]}x{p_img.shape[0]})", fill=(180, 214, 255))

    psp = penguin_decomposed["sprites"]
    smile_blush_card = np.zeros((160, 360, 4), dtype=np.uint8)
    smile_blush_card = alpha_composite_over(smile_blush_card, psp["penguin_eyes_smile"][0], 43, 14)
    smile_blush_card = alpha_composite_over(smile_blush_card, psp["penguin_blush_overlay"][0], 2, 76)
    p_panels = [
        ("Penguin Wingless Body (Smooth)", psp["penguin_body"][0]),
        ("Left Wing (Seamless Overbleed)", psp["penguin_wing_left"][0]),
        ("Right Wing (Seamless Overbleed)", psp["penguin_wing_right"][0]),
        ("Smile Eyes (Bezier) + Blush", smile_blush_card),
    ]
    peng_sim = np.zeros((1024, 1024, 4), dtype=np.uint8)
    for side, ang in (("left", -30.0), ("right", 30.0)):
        w_img, (wx, wy, ww, wh) = psp[f"penguin_wing_{side}"]
        pvx, pvy = penguin_decomposed["pivots"][f"{side}_wing"]
        tmp = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
        tmp.paste(Image.fromarray(w_img, mode="RGBA"), (wx, wy))
        rot = tmp.rotate(ang, resample=Image.Resampling.BICUBIC, center=(pvx, pvy))
        peng_sim = alpha_composite_over(peng_sim, np.array(rot, dtype=np.uint8), 0, 0)
    pb_img, (pbx, pby, _, _) = psp["penguin_body"]
    peng_sim = alpha_composite_over(peng_sim, pb_img, pbx, pby)
    ps_img, (psx, psy, _, _) = psp["penguin_eyes_smile"]
    peng_sim = alpha_composite_over(peng_sim, ps_img, psx, psy)
    pbl_img, (pblx, pbly, _, _) = psp["penguin_blush_overlay"]
    peng_sim = alpha_composite_over(peng_sim, pbl_img, pblx, pbly)
    peng_sim_crop, _ = tight_crop_rgba(peng_sim, pad=8)
    p_panels.append(("Flap +/-30deg + Smile Sim", peng_sim_crop))

    for i, (lbl, img) in enumerate(p_panels):
        sc = min(310 / max(img.shape[1], 1), 390 / max(img.shape[0], 1))
        nw, nh = max(8, int(round(img.shape[1] * sc))), max(8, int(round(img.shape[0] * sc)))
        comp = _compose_on_bg(img, dark_bg).resize((nw, nh), Image.Resampling.LANCZOS)
        px = 24 + i * 344 + (310 - nw) // 2
        py = 500 + (390 - nh) // 2
        a3.paste(comp, (px, py))
        d3.text((24 + i * 344, 904), lbl, fill=(255, 224, 160))

    p3 = audit_dir / "audit_03_poses_and_penguin.png"
    a3.save(p3)
    outputs.append(p3)

    # --- AUDIT 04: 4 New 2D Master-Art Mascots on Dark & Light + Real Composer Rim & Paws Alignment ---
    has_paws = paws_rgba is not None and paws_rgba.shape[:2] == (384, 512)
    rows = 3 if has_paws else 2
    a4 = Image.new("RGB", (2112, 44 + rows * 408), (24, 28, 42))
    d4 = ImageDraw.Draw(a4)
    d4.text(
        (16, 10),
        "AUDIT 04 - 4 New 2D Peeking Mascots (512x384): Dark #0b1020 | White #ffffff | Live Composer Rim (y=311) + Paws Overlay",
        fill=(240, 244, 255),
    )

    m_order = [
        "saber-mascot-knight.webp",
        "saber-mascot-knight-blink.webp",
        "saber-mascot-knight-happy.webp",
        "saber-mascot-knight-thinking.webp",
    ]
    rim_y = 311
    for i, fname in enumerate(m_order):
        m_rgba = mascots[fname]
        px = 16 + i * 522
        a4.paste(_compose_on_bg(m_rgba, dark_bg), (px, 44))
        a4.paste(_compose_on_bg(m_rgba, white_bg), (px, 452))
        d4.text((px + 4, 432), f"{fname} (Dark / White)", fill=(200, 222, 255))

        if has_paws:
            ui_bg = Image.new("RGBA", (512, 384), (*dark_bg, 255))
            ui_bg.alpha_composite(Image.fromarray(m_rgba, mode="RGBA"))
            rim_box = Image.new("RGBA", (512, 384), (0, 0, 0, 0))
            rbd = ImageDraw.Draw(rim_box)
            rbd.rounded_rectangle((12, rim_y, 500, 383), radius=24, fill=(24, 28, 42, 255), outline=(92, 112, 156, 220), width=3)
            ui_bg.alpha_composite(rim_box)
            ui_bg.alpha_composite(Image.fromarray(paws_rgba, mode="RGBA"))
            a4.paste(ui_bg.convert("RGB"), (px, 860))
            d4.text((px + 4, 840), f"{fname} + Composer Rim (y=311) + Paws", fill=(255, 224, 160))

    p4 = audit_dir / "audit_04_mascot_before_after.png"
    a4.save(p4)
    outputs.append(p4)

    # --- AUDIT 05: 4 New Extra Actions (leap/command/note/guard) + 200% VFX Zoom + 2D Paws & 4 Heads Rim Overlay ---
    if actions_decomposed is not None:
        act_full = actions_decomposed["full_rgba"]
        act_sp = actions_decomposed.get("raw_sprites", actions_decomposed["sprites"])
        a5 = Image.new("RGB", (2120, 2110), (20, 24, 38))
        d5 = ImageDraw.Draw(a5)
        d5.text(
            (16, 10),
            "AUDIT 05 - 4 Extra Actions (leap / command / note / guard) Dual-BG + 200% VFX Edge Zoom + 2D Knight Paws & Rim (y=311) Overlay",
            fill=(240, 244, 255),
        )

        act_order = ("leap", "command", "note", "guard")
        cell_w, cell_h = 508, 408
        for i, aname in enumerate(act_order):
            img_a = act_sp[aname][0]
            ih, iw = img_a.shape[:2]
            sc = min((cell_w - 16) / max(iw, 1), (cell_h - 16) / max(ih, 1), 1.0)
            nw, nh = int(round(iw * sc)), int(round(ih * sc))
            comp_d = _compose_on_bg(img_a, dark_bg)
            comp_w = _compose_on_bg(img_a, white_bg)
            if sc < 0.999:
                comp_d = comp_d.resize((nw, nh), Image.Resampling.LANCZOS)
                comp_w = comp_w.resize((nw, nh), Image.Resampling.LANCZOS)
            px = 16 + i * 524
            # Solid dark/white cells so silhouette boundaries are unmistakable
            card_d = Image.new("RGB", (cell_w, cell_h), dark_bg)
            card_d.paste(comp_d, ((cell_w - nw) // 2, (cell_h - nh) // 2))
            card_w = Image.new("RGB", (cell_w, cell_h), white_bg)
            card_w.paste(comp_w, ((cell_w - nw) // 2, (cell_h - nh) // 2))
            a5.paste(card_d, (px, 44))
            a5.paste(card_w, (px, 480))
            d5.text((px + 4, 456), f"Action: {aname} ({iw}x{ih}) | Dark #0b1020 / White #ffffff", fill=(195, 220, 255))

        # Middle band: 200% NEAREST pixel zooms of command star-ring & guard ice-blue shield (Dark & White)
        fx_y = 928
        d5.text(
            (16, fx_y - 24),
            "200% Edge Zoom | Command Translucent Gold-Blue Star Ring & Guard Ice-Blue Star Shield Halo (Dark #0b1020 vs White #ffffff)",
            fill=(255, 224, 160),
        )
        cmd_roi = act_full[82:208, 662:812]   # 150x126 -> 200% = 300x252
        grd_roi = act_full[545:725, 694:844]  # 150x180 -> 200% = 300x360
        fx_panels = [
            ("command star-ring 200% (#0b1020)", cmd_roi, dark_bg),
            ("command star-ring 200% (#ffffff)", cmd_roi, white_bg),
            ("guard star-shield 200% (#0b1020)", grd_roi, dark_bg),
            ("guard star-shield 200% (#ffffff)", grd_roi, white_bg),
        ]
        for idx, (lbl, roi, bg) in enumerate(fx_panels):
            rh, rw = roi.shape[:2]
            z = _compose_on_bg(roi, bg).resize((rw * 2, rh * 2), Image.Resampling.NEAREST)
            px = 16 + idx * 524 + (508 - z.width) // 2
            py = fx_y + (360 - z.height) // 2
            a5.paste(z, (px, py))
            d5.text((16 + idx * 524 + 4, fx_y + 366), lbl, fill=(210, 228, 255))

        # Lower band 1: 2D Knight Paws 200% Dark & White + Light-Theme Composer Preview
        paw_y = 1344
        d5.text(
            (16, paw_y - 24),
            "New 2D Master-Art Knight Gloves (saber-mascot-paws.webp 512x384): 200% Dual-BG Edge Audit + Light Composer Preview",
            fill=(255, 224, 160),
        )
        if has_paws:
            p_sub = paws_rgba[258:366, 102:410]  # 308x108 -> 200% = 616x216
            pz_d = _compose_on_bg(p_sub, dark_bg).resize((p_sub.shape[1] * 2, p_sub.shape[0] * 2), Image.Resampling.NEAREST)
            pz_w = _compose_on_bg(p_sub, white_bg).resize((p_sub.shape[1] * 2, p_sub.shape[0] * 2), Image.Resampling.NEAREST)
            a5.paste(pz_d, (16, paw_y))
            a5.paste(pz_w, (656, paw_y))
            d5.text((20, paw_y + 220), "2D Knight Paws 200% on #0b1020 (Zero White Halo, Intact White Cuffs)", fill=(195, 220, 255))
            d5.text((660, paw_y + 220), "2D Knight Paws 200% on #ffffff (Crisp Lavender-Gray Anime Lineart)", fill=(195, 220, 255))

            # Light theme composer preview (real rim_y=311)
            ui_l = Image.new("RGBA", (512, 384), (246, 248, 253, 255))
            ui_l.alpha_composite(Image.fromarray(mascots["saber-mascot-knight.webp"], mode="RGBA"))
            rim_l = Image.new("RGBA", (512, 384), (0, 0, 0, 0))
            rdl = ImageDraw.Draw(rim_l)
            rdl.rounded_rectangle((12, rim_y, 500, 383), radius=24, fill=(255, 255, 255, 255), outline=(202, 212, 232, 255), width=3)
            ui_l.alpha_composite(rim_l)
            ui_l.alpha_composite(Image.fromarray(paws_rgba, mode="RGBA"))
            ui_l_thumb = ui_l.convert("RGB").resize((348, 261), Image.Resampling.LANCZOS)
            a5.paste(ui_l_thumb, (1320, paw_y - 8))
            d5.text((1686, paw_y + 24), "Light Theme Composer Preview", fill=(255, 228, 168))
            d5.text((1686, paw_y + 46), "Rim y = 311 (112x84 -> 512x384)", fill=(200, 216, 245))
            d5.text((1686, paw_y + 68), "Left cx=164, Right cx=348", fill=(200, 216, 245))
            d5.text((1686, paw_y + 90), "Top y=268, 5 Fingers y~311..353", fill=(200, 216, 245))

            # Lower band 2: Full 1:1 512x384 live composer rim (y=311) overlay with all 4 2D Knight heads!
            ov_y = 1654
            d5.text(
                (16, ov_y - 24),
                "Live style.css Composer Top Rim (y=311) + New 2D Knight Paws Overlaid on All 4 2D Knight Portraits (knight / blink / happy / thinking)",
                fill=(255, 224, 160),
            )
            for i, fname in enumerate(m_order):
                m_rgba = mascots[fname]
                px = 16 + i * 524
                ui_bg = Image.new("RGBA", (512, 384), (*dark_bg, 255))
                ui_bg.alpha_composite(Image.fromarray(m_rgba, mode="RGBA"))
                rim_box = Image.new("RGBA", (512, 384), (0, 0, 0, 0))
                rbd = ImageDraw.Draw(rim_box)
                rbd.rounded_rectangle((12, rim_y, 500, 383), radius=24, fill=(24, 28, 42, 255), outline=(92, 112, 156, 220), width=3)
                ui_bg.alpha_composite(rim_box)
                ui_bg.alpha_composite(Image.fromarray(paws_rgba, mode="RGBA"))
                a5.paste(ui_bg.convert("RGB"), (px, ov_y))
                d5.text((px + 4, ov_y + 392), f"{fname} + 2D Paws (rim y=311)", fill=(210, 228, 255))

        p5 = audit_dir / "audit_05_extra_actions_and_paws.png"
        a5.save(p5)
        outputs.append(p5)

    # --- AUDIT 06: 9-Pose Unified Head-Scale & Ground-Line + 7 Articulated Limbs Dual-BG + Extreme-Angle Zero-Gap Sim ---
    if rig_spec is not None and actions_decomposed is not None:
        a6_w, a6_h = 2520, 1680
        a6 = Image.new("RGB", (a6_w, a6_h), (16, 20, 34))
        d6 = ImageDraw.Draw(a6)
        d6.text(
            (18, 12),
            "AUDIT 06 - Row 1: All 9 Poses via Real computePoseDestRect (1:1 Unified Head Scale <= +/-2% + Red Ground Line) | Row 2: 7 Articulated Parts Dark & White | Row 3: +/- Extreme Swing Composites (0 Gap)",
            fill=(245, 248, 255),
        )

        # ---- ROW 1: All 9 poses side by side via real computePoseDestRect ----
        r1_y0 = 42
        r1_cell_w = 276
        r1_cell_h = 340
        disp_scale = 0.305  # 1024 canonical -> 312.3px
        y_top_pad = 16
        all_part_imgs = {
            **poses_decomposed.get("part_sprites", {}),
            **actions_decomposed.get("part_sprites", {}),
        }
        all_bodies = {
            **poses_decomposed.get("poses", {}),
            **actions_decomposed.get("sprites", {}),
        }
        all_parts_defs = {
            **poses_decomposed.get("parts", {}),
            **actions_decomposed.get("parts", {}),
        }

        pose_order_9 = ("idle", "wave", "read", "sword", "sleep", "leap", "command", "note", "guard")
        idle_target_h = float(rig_spec["coordinateSpace"].get("targetHeadH", 322.0))
        ground_y_canon = float(rig_spec["coordinateSpace"].get("groundLineY", 952.0))
        red_ground_y = r1_y0 + y_top_pad + int(round(ground_y_canon * disp_scale))
        blue_ht_y = r1_y0 + y_top_pad + int(round(123.0 * disp_scale))
        blue_ch_y = r1_y0 + y_top_pad + int(round(445.0 * disp_scale))

        for idx, pname in enumerate(pose_order_9):
            cx_cell = 18 + idx * r1_cell_w
            cell = Image.new("RGBA", (r1_cell_w - 6, r1_cell_h), (*dark_bg, 255))
            if pname == "idle":
                comp_img = knight_decomposed["full_rgba"]
                dst = {"x": 0.0, "y": 0.0, "w": 1024.0, "h": 1024.0}
                sc_head = idle_target_h
                ht_y_c, ch_y_c = 123.0, 445.0
                scale_lbl = "1.000"
            else:
                p_sp = rig_spec["poses"][pname]
                body_arr = all_bodies[pname][0]
                p_defs = all_parts_defs.get(pname, [])
                # Neutral rest composite (read eyes open -> opacity=0)
                neutral_xf = {"read_eyes_closed": {"opacity": 0.0}} if pname == "read" else {}
                comp_img = _composite_pose_with_parts(body_arr, p_defs, all_part_imgs, neutral_xf)
                dst = _compute_pose_dest_rect_py(rig_spec, pname, p_sp)
                m = p_sp["metrics"]
                sc_head = float(m["scaledHeadH"])
                s_val = float(p_sp["stageScale"])
                ht_y_c = dst["y"] + float(m["headTopLocal"][1]) * s_val
                ch_y_c = dst["y"] + float(m["chinLocal"][1]) * s_val
                scale_lbl = f"{s_val:.3f}"

            dw = max(4, int(round(dst["w"] * disp_scale)))
            dh = max(4, int(round(dst["h"] * disp_scale)))
            resized = Image.fromarray(comp_img, mode="RGBA").resize((dw, dh), Image.Resampling.LANCZOS)
            ox = int(round((r1_cell_w - 6) * 0.5 + (dst["x"] - 508.0) * disp_scale))
            oy = y_top_pad + int(round(dst["y"] * disp_scale))
            # Clip cleanly within cell
            tmp_layer = Image.new("RGBA", cell.size, (0, 0, 0, 0))
            tmp_layer.paste(resized, (ox, oy))
            cell.alpha_composite(tmp_layer)

            dc = ImageDraw.Draw(cell)
            loc_ht = y_top_pad + int(round(ht_y_c * disp_scale))
            loc_ch = y_top_pad + int(round(ch_y_c * disp_scale))
            dc.line([(8, loc_ht), (r1_cell_w - 14, loc_ht)], fill=(96, 224, 255, 220), width=1)
            dc.line([(8, loc_ch), (r1_cell_w - 14, loc_ch)], fill=(96, 224, 255, 220), width=1)
            a6.paste(cell.convert("RGB"), (cx_cell, r1_y0))
            err_pct = (sc_head - idle_target_h) / max(idle_target_h, 1.0) * 100.0
            d6.text((cx_cell + 4, r1_y0 + 3), f"{pname} s={scale_lbl}", fill=(255, 228, 152))
            d6.text((cx_cell + 4, r1_y0 + r1_cell_h + 4), f"headH={sc_head:.1f}px ({err_pct:+.2f}%)", fill=(168, 222, 255))

        # Global horizontal reference lines across Row 1
        d6.line([(18, red_ground_y), (a6_w - 18, red_ground_y)], fill=(255, 72, 72), width=2)
        d6.line([(18, blue_ht_y), (a6_w - 18, blue_ht_y)], fill=(86, 156, 255), width=1)
        d6.line([(18, blue_ch_y), (a6_w - 18, blue_ch_y)], fill=(86, 156, 255), width=1)

        # ---- ROW 2: All 7 articulated parts on #0b1020 Dark & #ffffff White ----
        r2_y0 = 428
        d6.text(
            (18, r2_y0 - 22),
            "ROW 2 - 7 Isolated Articulated Parts & Overbleed Edge Audit (Top: #0b1020 Dark | Bottom: #ffffff White)",
            fill=(255, 224, 160),
        )
        part_order = (
            ("wave_arm", "wave: Right Waving Arm"),
            ("sword_arm", "sword: Sword + Right Arm"),
            ("note_quill_hand", "note: Quill + Writing Hand"),
            ("command_arm", "command: Pointing Arm"),
            ("command_ring", "command: Floating Star Ring"),
            ("guard_shield", "guard: 8-Point Star Shield"),
            ("read_eyes_closed", "read: Seated Blink Eyes"),
        )
        r2_cw = 352
        r2_ch = 210
        for idx, (pid, plbl) in enumerate(part_order):
            pimg = all_part_imgs[pid]
            ih, iw = pimg.shape[:2]
            sc = min((r2_cw - 20) / max(iw, 1), (r2_ch - 18) / max(ih, 1), 2.4)
            nw, nh = max(8, int(round(iw * sc))), max(8, int(round(ih * sc)))
            comp_d = _compose_on_bg(pimg, dark_bg).resize((nw, nh), Image.Resampling.LANCZOS)
            comp_w = _compose_on_bg(pimg, white_bg).resize((nw, nh), Image.Resampling.LANCZOS)
            px = 18 + idx * (r2_cw + 4)
            card_d = Image.new("RGB", (r2_cw, r2_ch), dark_bg)
            card_d.paste(comp_d, ((r2_cw - nw) // 2, (r2_ch - nh) // 2))
            card_w = Image.new("RGB", (r2_cw, r2_ch), white_bg)
            card_w.paste(comp_w, ((r2_cw - nw) // 2, (r2_ch - nh) // 2))
            a6.paste(card_d, (px, r2_y0))
            a6.paste(card_w, (px, r2_y0 + r2_ch + 6))
            d6.text((px + 4, r2_y0 + r2_ch * 2 + 12), f"{plbl} ({iw}x{ih})", fill=(200, 224, 255))

        # ---- ROW 3: Extreme +/- swing angle composite simulation for every articulated pose (0-gap verification) ----
        r3_y0 = 910
        d6.text(
            (18, r3_y0 - 22),
            "ROW 3 - Articulated Extreme Swing Angle & Blink Composite Simulation (Verifying 0 Gap, 0 Tear, 0 Ghosting)",
            fill=(255, 224, 160),
        )
        sim_cases = [
            ("wave -14deg (Up)", "wave", {"wave_arm": {"angleDeg": 14.0}}),
            ("wave +14deg (Down)", "wave", {"wave_arm": {"angleDeg": -14.0}}),
            ("sword -7deg (Raise)", "sword", {"sword_arm": {"angleDeg": -7.0}}),
            ("sword +9deg (Swing)", "sword", {"sword_arm": {"angleDeg": 9.0}}),
            ("note Write Left", "note", {"note_quill_hand": {"angleDeg": -6.8, "dx": -1.4, "dy": 0.6}}),
            ("note Write Right", "note", {"note_quill_hand": {"angleDeg": 6.8, "dx": 1.4, "dy": -0.5}}),
            ("command Point + Ring", "command", {"command_arm": {"angleDeg": -7.5}, "command_ring": {"angleDeg": 11.0, "dy": -4.0, "scale": 1.05}}),
            ("command Sweep + Ring", "command", {"command_arm": {"angleDeg": 7.5}, "command_ring": {"angleDeg": -11.0, "dy": 3.0, "scale": 0.96}}),
            ("guard Brace Push", "guard", {"guard_shield": {"angleDeg": -4.2, "dx": -2.2, "scale": 1.03}}),
            ("guard Counter Spin", "guard", {"guard_shield": {"angleDeg": 4.2, "dx": 1.4, "scale": 0.985}}),
            ("read Eyes Open", "read", {"read_eyes_closed": {"opacity": 0.0}}),
            ("read Blink 100%", "read", {"read_eyes_closed": {"opacity": 1.0}}),
        ]
        # 2 sub-rows x 6 columns in Row 3
        s_cw, s_ch = 408, 344
        for idx, (lbl, pname, xform) in enumerate(sim_cases):
            col_i = idx % 6
            row_i = idx // 6
            body_arr = all_bodies[pname][0]
            p_defs = all_parts_defs.get(pname, [])
            sim_rgba = _composite_pose_with_parts(body_arr, p_defs, all_part_imgs, xform)
            ih, iw = sim_rgba.shape[:2]
            sc = min((s_cw - 16) / max(iw, 1), (s_ch - 26) / max(ih, 1))
            nw, nh = max(8, int(round(iw * sc))), max(8, int(round(ih * sc)))
            comp_d = _compose_on_bg(sim_rgba, dark_bg).resize((nw, nh), Image.Resampling.LANCZOS)
            px = 18 + col_i * (s_cw + 8)
            py = r3_y0 + row_i * (s_ch + 28)
            card = Image.new("RGB", (s_cw, s_ch), dark_bg)
            card.paste(comp_d, ((s_cw - nw) // 2, (s_ch - nh) // 2))
            a6.paste(card, (px, py))
            d6.text((px + 6, py + s_ch + 4), lbl, fill=(255, 228, 168))

        p6 = audit_dir / "audit_06_unified_scale_and_limbs.png"
        a6.save(p6)
        outputs.append(p6)

    # --- AUDIT 07: 3x Composer Rim Paws Grip (Old vs New, Dark & Light) + 5-Layer Live Peeking 4-State Sim ---
    if paws_rgba is not None:
        crop_box = (148, 64, 868, 604)
        yy_m, xx_m = np.mgrid[0:384, 0:512].astype(np.float32)
        bot_fade = np.clip((362.0 - yy_m) / 30.0, 0.0, 1.0)
        lower_y_t = np.clip((yy_m - 302.0) / 26.0, 0.0, 1.0)
        cape_side_keep = (
            np.clip((xx_m - 122.0) / 38.0, 0.0, 1.0)
            * np.clip((390.0 - xx_m) / 38.0, 0.0, 1.0)
        )
        torso_mask = bot_fade * (1.0 - lower_y_t * (1.0 - cape_side_keep))

        def _render_peeking_5stack(
            *,
            blink: float = 0.0,
            smile_eyes: bool = False,
            gaze_x: float = 0.0,
            gaze_y: float = 0.0,
            mouth: str = "mouth_0",
            brow: str = "brow_normal",
            blush_alpha: float = 0.22,
            sparkle_alpha: float = 0.14,
            ahoge_deg: float = 0.0,
            head_tilt_deg: float = 0.0,
            head_dy_px: float = 0.0,
        ) -> np.ndarray:
            full = render_face_5stack(
                knight_decomposed,
                blink=blink,
                smile_eyes=smile_eyes,
                gaze_x=gaze_x,
                gaze_y=gaze_y,
                mouth=mouth,
                brow=brow,
                blush_alpha=blush_alpha,
                sparkle_alpha=sparkle_alpha,
                include_ahoge_ribbon=False,
            )
            # Re-add ribbon_tails behind and rotated ahoge on top for lively peeking simulation
            sprites = knight_decomposed["sprites"]
            base_c = np.zeros((1024, 1024, 4), dtype=np.uint8)
            rb_img, (rx, ry, _, _) = sprites["ribbon_tails"]
            base_c = alpha_composite_over(base_c, rb_img, rx, ry)
            base_c = alpha_composite_over(base_c, full, 0, 0)
            ah_img, (ax, ay, aw, ah) = sprites["ahoge"]
            if abs(ahoge_deg) > 0.05:
                ah_full = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
                ah_full.paste(Image.fromarray(ah_img, mode="RGBA"), (ax, ay))
                ah_rot = ah_full.rotate(
                    -ahoge_deg,
                    resample=Image.Resampling.BICUBIC,
                    center=(506.0, 134.0),
                )
                base_c = alpha_composite_over(base_c, np.array(ah_rot, dtype=np.uint8), 0, 0)
            else:
                base_c = alpha_composite_over(base_c, ah_img, ax, ay)

            if abs(head_tilt_deg) > 0.05 or abs(head_dy_px) > 0.05:
                pil_full = Image.fromarray(base_c, mode="RGBA")
                if abs(head_tilt_deg) > 0.05:
                    pil_full = pil_full.rotate(
                        -head_tilt_deg,
                        resample=Image.Resampling.BICUBIC,
                        center=(508.0, 456.0),
                    )
                if abs(head_dy_px) > 0.05:
                    shifted = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
                    shifted.paste(pil_full, (0, int(round(head_dy_px))))
                    pil_full = shifted
                base_c = np.array(pil_full, dtype=np.uint8)

            x0, y0, x1, y1 = crop_box
            sub = base_c[y0:y1, x0:x1]
            arr = np.array(
                Image.fromarray(sub, mode="RGBA").resize((512, 384), Image.Resampling.LANCZOS),
                dtype=np.uint8,
            )
            arr[..., 3] = np.clip(
                np.round(arr[..., 3].astype(np.float32) * torso_mask),
                0,
                255,
            ).astype(np.uint8)
            return edge_pad_rgba(arr, iters=3)

        def _render_composer_card(
            head_rgba: np.ndarray,
            paws_layer: np.ndarray,
            *,
            theme: str = "dark",
            prompt_text: str = "",
            show_zzz: bool = False,
            show_sparkle: bool = False,
            cursor_x: int | None = None,
        ) -> Image.Image:
            cw, ch = 544, 424
            ox, oy = 16, 10
            rim_y = oy + 311
            if theme == "dark":
                page_bg = (14, 18, 30)
                box_bg = (22, 27, 42)
                border_col = (76, 130, 245)
                inner_hi = (112, 168, 255)
                txt_col = (212, 224, 246)
                zzz_c1, zzz_c2 = (168, 205, 255), (230, 198, 126)
            else:
                page_bg = (244, 246, 251)
                box_bg = (255, 255, 255)
                border_col = (154, 176, 212)
                inner_hi = (222, 232, 248)
                txt_col = (44, 56, 82)
                zzz_c1, zzz_c2 = (59, 91, 219), (154, 119, 68)

            buf = np.zeros((ch, cw, 4), dtype=np.uint8)
            buf[..., :3] = page_bg
            buf[..., 3] = 255
            # Layer 1: 5-stack live peeking Saber behind rim
            buf = alpha_composite_over(buf, head_rgba, ox, oy)
            # Layer 2: Composer surface & top rim at exact rim_y = 311
            im = Image.fromarray(buf, mode="RGBA")
            dr = ImageDraw.Draw(im)
            dr.rounded_rectangle(
                [12, rim_y, cw - 12, ch - 12],
                radius=32,
                fill=(*box_bg, 255),
                outline=(*border_col, 255),
                width=4,
            )
            dr.line([(44, rim_y + 4), (cw - 44, rim_y + 4)], fill=(*inner_hi, 120), width=2)
            if prompt_text:
                dr.text((34, rim_y + 46), prompt_text, fill=(*txt_col, 230))
            if cursor_x is not None:
                dr.line([(cursor_x, rim_y + 42), (cursor_x, rim_y + 62)], fill=(96, 178, 255, 255), width=2)
            if show_zzz:
                for (zx, zy, sz, col) in ((408, 76, 17, zzz_c1), (434, 50, 21, zzz_c2), (464, 24, 24, zzz_c1)):
                    dr.line([(zx, zy), (zx + sz, zy), (zx, zy + sz), (zx + sz, zy + sz)], fill=(*col, 235), width=4)
            if show_sparkle:
                sx, sy, sr = 216, 40, 14
                inner = 4
                pts = [
                    (sx, sy - sr), (sx + inner, sy - inner), (sx + sr, sy), (sx + inner, sy + inner),
                    (sx, sy + sr), (sx - inner, sy + inner), (sx - sr, sy), (sx - inner, sy - inner),
                ]
                dr.polygon(pts, fill=(248, 220, 142, 238))
            buf = np.array(im, dtype=np.uint8)
            # Layer 3: Gripping 2D paws in front of rim
            buf = alpha_composite_over(buf, paws_layer, ox, oy)
            return Image.fromarray(buf, mode="RGBA").convert("RGB")

        a7_w, a7_h = 2248, 960
        a7 = Image.new("RGB", (a7_w, a7_h), (12, 15, 24))
        d7 = ImageDraw.Draw(a7)
        d7.text(
            (18, 12),
            "AUDIT 07 (3x+ Zoom) - Row 1: Old vs New 2D Gripping Paws (Dark Blue Rim & Light Gray-Blue Rim) | Row 2: Live 5-Layer Canvas 2D Peeking x New Paws (Gaze Left / Right / Typing Caret + Ahoge Bounce / 90s Nap)",
            fill=(248, 234, 186),
        )

        neutral_head = mascots["saber-mascot-knight.webp"]
        old_paws_ref = legacy_paws_rgba if legacy_paws_rgba is not None else paws_rgba

        row1_cards = [
            ("OLD PAWS · Dark Blue Rim (oversized + puffy sleeves)", _render_composer_card(neutral_head, old_paws_ref, theme="dark")),
            ("NEW PAWS · Dark Blue Rim (-21% scale, shoulder-fit, rim shadow)", _render_composer_card(neutral_head, paws_rgba, theme="dark")),
            ("OLD PAWS · Light Gray-Blue Rim (floating sleeve cuffs)", _render_composer_card(neutral_head, old_paws_ref, theme="light")),
            ("NEW PAWS · Light Gray-Blue Rim (seamless natural grip)", _render_composer_card(neutral_head, paws_rgba, theme="light")),
        ]
        for idx, (lbl, card_im) in enumerate(row1_cards):
            px = 18 + idx * (544 + 12)
            py = 56
            d7.text((px + 4, py - 20), lbl, fill=(210, 230, 255) if idx % 2 == 1 else (180, 190, 212))
            a7.paste(card_im, (px, py))

        head_left = _render_peeking_5stack(gaze_x=-0.92, gaze_y=-0.10, head_tilt_deg=-2.8, ahoge_deg=-6.0, blush_alpha=0.22, sparkle_alpha=0.18)
        head_right = _render_peeking_5stack(gaze_x=0.92, gaze_y=-0.10, head_tilt_deg=2.8, ahoge_deg=6.0, blush_alpha=0.22, sparkle_alpha=0.18)
        head_typing = _render_peeking_5stack(
            gaze_x=0.32,
            gaze_y=0.76,
            mouth="mouth_1",
            brow="brow_normal",
            blush_alpha=0.44,
            sparkle_alpha=0.24,
            ahoge_deg=15.0,
            head_tilt_deg=-3.2,
            head_dy_px=4.0,
        )
        head_nap = _render_peeking_5stack(
            blink=1.0,
            mouth="mouth_0",
            brow="brow_normal",
            blush_alpha=0.30,
            sparkle_alpha=0.0,
            ahoge_deg=-2.5,
            head_tilt_deg=1.8,
            head_dy_px=5.0,
        )

        row2_cards = [
            (
                "LIVE 5-STACK · Gaze Left (gazeX=-0.92 · sclera source-atop)",
                _render_composer_card(head_left, paws_rgba, theme="dark", prompt_text="Pointer at left -> starlight iris tracks left"),
            ),
            (
                "LIVE 5-STACK · Gaze Right (gazeX=+0.92 · bangs always on top)",
                _render_composer_card(head_right, paws_rgba, theme="dark", prompt_text="Pointer at right -> parallax + ribbon sway"),
            ),
            (
                "LIVE 5-STACK · Typing Caret Follow + Ahoge Bounce + Blush + Mouth_1",
                _render_composer_card(
                    head_typing,
                    paws_rgba,
                    theme="dark",
                    prompt_text="Typing: Checking Avalon 5-layer live gaze...",
                    show_sparkle=True,
                    cursor_x=312,
                ),
            ),
            (
                "LIVE 5-STACK · 90s Nap (100% Closed Eyes + Zzz · Light Theme)",
                _render_composer_card(
                    head_nap,
                    paws_rgba,
                    theme="light",
                    prompt_text="90s idle -> peaceful sleep, click or type to wake",
                    show_zzz=True,
                ),
            ),
        ]
        for idx, (lbl, card_im) in enumerate(row2_cards):
            px = 18 + idx * (544 + 12)
            py = 512
            d7.text((px + 4, py - 20), lbl, fill=(255, 224, 152))
            a7.paste(card_im, (px, py))

        p7 = audit_dir / "audit_07_paws_grip_and_peeking.png"
        a7.save(p7)
        outputs.append(p7)

    # --- AUDIT 08: One-Master Two-Segment Split (Full Arms Behind Rim + Half-Fingers In Front) 3x Audit ---
    if peeking_ledge is not None and paws_rgba is not None:
        a8_w, a8_h = 2248, 1080
        a8 = Image.new("RGB", (a8_w, a8_h), (12, 15, 24))
        d8 = ImageDraw.Draw(a8)
        d8.text(
            (18, 12),
            "AUDIT 08 (3x Zoom) - Row 1: Peeking Ledge Master | Behind-Rim Locked Arms/Torso (peeking_torso, Dark & White) | Front-Only Half-Fingertips 3x (saber-mascot-paws.webp, 0 Cuff/Back)",
            fill=(248, 234, 186),
        )

        # Row 1 Panel 1: New peeking ledge master (cropped cleanly around full character, white bg + dark cutout)
        m_raw_rgba = peeking_ledge["master_rgba"]
        m_crop = m_raw_rgba[76:714, 286:914]  # 628x638
        m_cell_w, m_cell_h = 720, 444
        p1_card = Image.new("RGB", (m_cell_w, m_cell_h), (18, 22, 34))
        # Left half on white, right half on dark #0b1020 so edge unmixing is immediately inspectable
        m_white = _compose_on_bg(m_crop, white_bg).resize((350, 356), Image.Resampling.LANCZOS)
        m_dark = _compose_on_bg(m_crop, dark_bg).resize((350, 356), Image.Resampling.LANCZOS)
        p1_card.paste(m_white, (6, 44))
        p1_card.paste(m_dark, (364, 44))
        dp1 = ImageDraw.Draw(p1_card)
        dp1.text((10, 12), "New Master (saber_knight_peeking_ledge_master.png) | White vs Dark Unmix", fill=(215, 232, 255))
        dp1.text((10, 412), "1152x864 -> ledge_y=676.5 mapped 100.00% to rim_y=311 (scale=0.562)", fill=(168, 210, 255))
        a8.paste(p1_card, (18, 48))

        # Row 1 Panel 2: Behind-rim locked arms/torso (peeking_torso sprite) on Dark & White
        t_sp = peeking_ledge["peeking_torso_sprite"]
        t_h, t_w = t_sp.shape[:2]
        p2_card = Image.new("RGB", (720, 444), (18, 22, 34))
        t_sc = min(696 / max(t_w, 1), 178 / max(t_h, 1))
        tnw, tnh = int(round(t_w * t_sc)), int(round(t_h * t_sc))
        t_dark = _compose_on_bg(t_sp, dark_bg).resize((tnw, tnh), Image.Resampling.LANCZOS)
        t_white = _compose_on_bg(t_sp, white_bg).resize((tnw, tnh), Image.Resampling.LANCZOS)
        p2_card.paste(t_dark, ((720 - tnw) // 2, 42))
        p2_card.paste(t_white, ((720 - tnw) // 2, 238))
        dp2 = ImageDraw.Draw(p2_card)
        dp2.text((10, 12), f"Segment A: Behind-Rim Locked Arms/Torso peeking_torso ({t_w}x{t_h}, z=6)", fill=(255, 224, 160))
        dp2.text((10, 222), "Top: Dark #0b1020 | Bottom: White #ffffff (0 static hair residue, +3.4px rim skirt)", fill=(180, 212, 255))
        a8.paste(p2_card, (754, 48))

        # Row 1 Panel 3: Front-only half-fingertips (saber-mascot-paws.webp) at 3x NEAREST zoom on Dark & White
        p3_card = Image.new("RGB", (740, 444), (18, 22, 34))
        # Crop x=166..346 (180px), y=292..342 (50px) -> 3x = 540x150 (shows empty space above y=309 too!)
        f_roi = paws_rgba[292:342, 166:346]
        fz_d = _compose_on_bg(f_roi, dark_bg).resize((f_roi.shape[1] * 3, f_roi.shape[0] * 3), Image.Resampling.NEAREST)
        fz_w = _compose_on_bg(f_roi, white_bg).resize((f_roi.shape[1] * 3, f_roi.shape[0] * 3), Image.Resampling.NEAREST)
        fx_off = (740 - fz_d.width) // 2
        p3_card.paste(fz_d, (fx_off, 50))
        p3_card.paste(fz_w, (fx_off, 246))
        dp3 = ImageDraw.Draw(p3_card)
        # Draw subtle green reference line for rim_y=311 ((311-292)*3 = 57px into ROI)
        rim_local = (311 - 292) * 3
        dp3.line([(fx_off, 50 + rim_local), (fx_off + fz_d.width, 50 + rim_local)], fill=(70, 220, 130), width=1)
        dp3.line([(fx_off, 246 + rim_local), (fx_off + fz_w.width, 246 + rim_local)], fill=(40, 175, 95), width=1)
        dp3.text((10, 12), "Segment B: Front Half-Fingertips 3x (saber-mascot-paws.webp, z=10, y>=309)", fill=(255, 224, 160))
        dp3.text((10, 206), "Dark #0b1020 (Green line = rim_y=311 | y<308 is 100% transparent, 0 cuffs/backs)", fill=(170, 220, 255))
        dp3.text((10, 404), "White #ffffff (Soft contact shadow strictly under fingertips y>=311)", fill=(170, 220, 255))
        a8.paste(p3_card, (1490, 48))

        # Row 2: 4x 3x-scale live composite cards on Dark Blue & Light Gray-Blue composers proving 0.00px lock
        d8.text(
            (18, 514),
            "Row 2 (3x Composite) - Head Tilts +/-3.5deg & Gaze Tracks Mouse/Typing Around neckPivot While Arms (z=6) & Half-Fingers (z=10) Stay 0.00px Pixel-Locked Across Rim!",
            fill=(248, 234, 186),
        )
        c8_left = _compose_peeking_with_torso_512(
            knight_decomposed, peeking_ledge,
            gaze_x=-0.92, gaze_y=-0.10, head_tilt_deg=-3.5, ahoge_deg=-7.5,
            head_dx_512=-1.4, head_dy_512=-0.6, blush_alpha=0.22, sparkle_alpha=0.18,
        )
        c8_right = _compose_peeking_with_torso_512(
            knight_decomposed, peeking_ledge,
            gaze_x=0.92, gaze_y=-0.10, head_tilt_deg=3.5, ahoge_deg=7.5,
            head_dx_512=1.4, head_dy_512=-0.6, blush_alpha=0.22, sparkle_alpha=0.18,
        )
        c8_typing = _compose_peeking_with_torso_512(
            knight_decomposed, peeking_ledge,
            gaze_x=0.35, gaze_y=0.78, mouth="mouth_1", brow="brow_normal",
            blush_alpha=0.44, sparkle_alpha=0.24, ahoge_deg=14.0,
            head_tilt_deg=-3.0, head_dx_512=0.5, head_dy_512=2.2,
        )
        c8_nap = _compose_peeking_with_torso_512(
            knight_decomposed, peeking_ledge,
            blink=1.0, mouth="mouth_0", brow="brow_normal",
            blush_alpha=0.30, sparkle_alpha=0.0, ahoge_deg=-2.5,
            head_tilt_deg=2.2, head_dx_512=0.4, head_dy_512=2.6,
        )

        row2_a8 = [
            (
                "1. Gaze Left (-3.5deg Head Tilt · Dark Blue Rim · 0px Lock)",
                _render_composer_card(c8_left, paws_rgba, theme="dark", prompt_text="Pointer left -> head tilts -3.5deg, arms+fingers 0px locked"),
            ),
            (
                "2. Gaze Right (+3.5deg Head Tilt · Dark Blue Rim · 0px Lock)",
                _render_composer_card(c8_right, paws_rgba, theme="dark", prompt_text="Pointer right -> head tilts +3.5deg, arms+fingers 0px locked"),
            ),
            (
                "3. Typing Caret + Tilt (-3.0deg) + Ahoge · Light Gray-Blue Rim",
                _render_composer_card(c8_typing, paws_rgba, theme="light", prompt_text="Typing: Checking arms+half-fingers lock...", show_sparkle=True, cursor_x=312),
            ),
            (
                "4. 90s Nap (100% Closed Eyes + Zzz) · Light Gray-Blue Rim",
                _render_composer_card(c8_nap, paws_rgba, theme="light", prompt_text="90s idle -> peaceful nap, seamless rim lock", show_zzz=True),
            ),
        ]
        for idx, (lbl, card_im) in enumerate(row2_a8):
            px = 18 + idx * (544 + 12)
            py = 564
            d8.text((px + 4, py - 20), lbl, fill=(255, 224, 152))
            a8.paste(card_im, (px, py))

        p8 = audit_dir / "audit_08_arms_and_half_fingers.png"
        a8.save(p8)
        outputs.append(p8)

    return outputs


# ---------------------------------------------------------------------------
# Manifest update & standalone layer exporter
# ---------------------------------------------------------------------------

def update_asset_manifest(repo_root: Path, asset_records: dict[str, dict[str, Any]]) -> None:
    """Atomically update assets/brand/avalon/asset-manifest.json with exact sha256, bytes & dimensions."""
    manifest_path = repo_root / "assets" / "brand" / "avalon" / "asset-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    # Update or append character_assets
    char_list = manifest.setdefault("character_assets", [])
    char_by_id = {e["id"]: e for e in char_list if isinstance(e, dict) and "id" in e}

    new_char_defs = [
        {
            "id": "saber-knight-rig-atlas",
            "form": "knight",
            "asset_kind": "25d-rig-atlas",
            "name": "圣光骑士 Saber 2.5D 星辉骨骼与 5 层脸栈图集",
            "path": "assets/brand/avalon/characters/saber/saber-knight-rig-atlas.webp",
            "web_url": "/brand/saber-knight-rig-atlas.webp",
            "fallback_url": "/brand/saber-knight-cutout.webp",
            "optional_local_asset": False,
            "alpha": True,
            "usage": ["saber-25d-rig", "sanctuary-stage", "saber-desktop-pet"],
            "license": DEFAULT_LICENSE,
        },
        {
            "id": "saber-knight-poses-atlas",
            "form": "knight",
            "asset_kind": "25d-poses-atlas",
            "name": "圣光骑士 Saber 4 大动态姿态透明图集",
            "path": "assets/brand/avalon/characters/saber/saber-knight-poses-atlas.webp",
            "web_url": "/brand/saber-knight-poses-atlas.webp",
            "fallback_url": "/brand/saber-knight-cutout.webp",
            "optional_local_asset": False,
            "alpha": True,
            "usage": ["saber-25d-rig", "saber-pose-transitions"],
            "license": DEFAULT_LICENSE,
        },
        {
            "id": "saber-knight-actions-atlas",
            "form": "knight",
            "asset_kind": "25d-actions-atlas",
            "name": "圣光骑士 Saber 4 大专属工作动作透明图集（跃窗/星环指挥/笔记/星盾警戒）",
            "path": "assets/brand/avalon/characters/saber/saber-knight-actions-atlas.webp",
            "web_url": "/brand/saber-knight-actions-atlas.webp",
            "fallback_url": "/brand/saber-knight-poses-atlas.webp",
            "optional_local_asset": False,
            "alpha": True,
            "usage": ["saber-25d-rig", "saber-pose-transitions", "saber-stage-director"],
            "license": DEFAULT_LICENSE,
        },
        {
            "id": "saber-penguin-rig-atlas",
            "form": "companion",
            "asset_kind": "25d-companion-rig-atlas",
            "name": "星冠企鹅 2.5D 分件骨骼与双翅图集",
            "path": "assets/brand/avalon/characters/saber/saber-penguin-rig-atlas.webp",
            "web_url": "/brand/saber-penguin-rig-atlas.webp",
            "fallback_url": "/brand/saber-penguin-companion.webp",
            "optional_local_asset": False,
            "alpha": True,
            "usage": ["saber-25d-rig", "penguin-companion-rig"],
            "license": DEFAULT_LICENSE,
        },
        {
            "id": "saber-knight-reference",
            "form": "knight",
            "asset_kind": "2d-master-reference",
            "name": "圣光骑士 Saber 获批原画 1:1 透明参照图",
            "path": "assets/brand/avalon/characters/saber/saber-knight-reference.webp",
            "web_url": "/brand/saber-knight-reference.webp",
            "fallback_url": "/brand/saber-knight-cutout.webp",
            "optional_local_asset": False,
            "alpha": True,
            "usage": ["saber-showcase-reference", "saber-25d-audit"],
            "license": DEFAULT_LICENSE,
        },
    ]

    for cdef in new_char_defs:
        if cdef["path"] not in asset_records:
            continue
        rec = asset_records[cdef["path"]]
        cdef["dimensions"] = rec["dimensions"]
        cdef["sha256"] = rec["sha256"]
        cdef["bytes"] = rec["bytes"]
        if cdef["id"] in char_by_id:
            char_by_id[cdef["id"]].update(cdef)
        else:
            char_list.append(cdef)

    # Update saber-penguin-companion if regenerated
    peng_rel = "assets/brand/avalon/characters/saber/saber-penguin-companion.webp"
    if peng_rel in asset_records and "saber-penguin-companion" in char_by_id:
        rec = asset_records[peng_rel]
        char_by_id["saber-penguin-companion"]["dimensions"] = rec["dimensions"]
        char_by_id["saber-penguin-companion"]["sha256"] = rec["sha256"]
        char_by_id["saber-penguin-companion"]["bytes"] = rec["bytes"]
        char_by_id["saber-penguin-companion"]["alpha"] = True

    # Update the 4 knight mascot entries + 2D knight foreground paws in mascot_assets
    mascot_name_map = {
        "saber-mascot-knight": ("2d-master-peeking-sprite", "2D 原画趴姿圣光骑士 Saber（常态）"),
        "saber-mascot-knight-blink": ("2d-master-peeking-sprite", "2D 原画趴姿圣光骑士 Saber（眨眼帧）"),
        "saber-mascot-knight-happy": ("2d-master-peeking-sprite", "2D 原画趴姿圣光骑士 Saber（欢呼/开心帧）"),
        "saber-mascot-knight-thinking": ("2d-master-peeking-sprite", "2D 原画趴姿圣光骑士 Saber（思考/星芒帧）"),
        "saber-mascot-paws": ("2d-master-foreground-paws", "2D 原画趴姿前景骑士手套压边层（圣光骑士露指轻甲手，兼默认槽位）"),
    }
    for item in manifest.get("mascot_assets", []):
        if not isinstance(item, dict):
            continue
        rel = str(item.get("path") or "").replace("\\", "/")
        if rel in asset_records:
            rec = asset_records[rel]
            item["sha256"] = rec["sha256"]
            item["bytes"] = rec["bytes"]
            item["dimensions"] = rec["dimensions"]
            item["optional_local_asset"] = False
            item["alpha"] = True
            if not item.get("license"):
                item["license"] = DEFAULT_LICENSE
            if item.get("id") in mascot_name_map:
                kind, title = mascot_name_map[item["id"]]
                item["asset_kind"] = kind
                item["name"] = title

    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def export_standalone_layers(
    export_dir: Path,
    knight_decomposed: dict[str, Any],
    poses_decomposed: dict[str, Any],
    penguin_decomposed: dict[str, Any],
    *,
    actions_decomposed: dict[str, Any] | None = None,
    paws_2d: dict[str, np.ndarray] | None = None,
) -> int:
    """Export all decomposed transparent PNG layers (including articulated pose limbs/props) for Live2D/Inochi2D reuse."""
    knight_dir = export_dir / "saber_knight"
    poses_dir = export_dir / "saber_poses"
    peng_dir = export_dir / "saber_penguin"
    for d in (knight_dir, poses_dir, peng_dir):
        d.mkdir(parents=True, exist_ok=True)

    count = 0
    for name, (img, _) in sorted(knight_decomposed["sprites"].items()):
        Image.fromarray(img, mode="RGBA").save(knight_dir / f"{name}.png")
        count += 1
    for name, (img, _) in sorted(poses_decomposed["poses"].items()):
        Image.fromarray(img, mode="RGBA").save(poses_dir / f"pose_{name}.png")
        count += 1
    for pname, pimg in sorted(poses_decomposed.get("part_sprites", {}).items()):
        Image.fromarray(pimg, mode="RGBA").save(poses_dir / f"part_{pname}.png")
        count += 1
    for name, (img, _) in sorted(penguin_decomposed["sprites"].items()):
        Image.fromarray(img, mode="RGBA").save(peng_dir / f"{name}.png")
        count += 1
    if actions_decomposed is not None:
        actions_dir = export_dir / "saber_actions"
        actions_dir.mkdir(parents=True, exist_ok=True)
        for name, (img, _) in sorted(actions_decomposed["sprites"].items()):
            Image.fromarray(img, mode="RGBA").save(actions_dir / f"action_{name}.png")
            count += 1
        for pname, pimg in sorted(actions_decomposed.get("part_sprites", {}).items()):
            Image.fromarray(pimg, mode="RGBA").save(actions_dir / f"part_{pname}.png")
            count += 1
    if paws_2d is not None:
        paws_dir = export_dir / "saber_paws"
        paws_dir.mkdir(parents=True, exist_ok=True)
        for key in ("paws_512", "left_raw", "right_raw"):
            Image.fromarray(paws_2d[key], mode="RGBA").save(paws_dir / f"{key}.png")
            count += 1
    return count


# ---------------------------------------------------------------------------
# Main entrypoint
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--masters-dir",
        type=Path,
        required=True,
        help=(
            "Directory containing saber_knight_master_front.png, saber_penguin_master.png, "
            "saber_poses_4grid_master.png, and optionally saber_actions_4grid_master.png & "
            "saber_knight_paws_2d_master.png"
        ),
    )
    parser.add_argument(
        "--expr-sheet",
        type=Path,
        required=True,
        help="Path to the official Saber expression reference sheet PNG",
    )
    parser.add_argument(
        "--out-repo",
        type=Path,
        default=DEFAULT_REPO_ROOT,
        help="Target avalon-relaydesk repository root (default: auto-detected)",
    )
    parser.add_argument(
        "--export-layers",
        type=Path,
        default=None,
        help="Optional directory to export standalone transparent PNG layers for Inochi2D/Live2D reuse",
    )
    parser.add_argument(
        "--audit-dir",
        type=Path,
        default=None,
        help="Optional external directory to write the 5 high-res dual-background verification audit PNGs",
    )
    parser.add_argument(
        "--update-manifest",
        action="store_true",
        help="Update assets/brand/avalon/asset-manifest.json with exact sha256/bytes/dimensions",
    )
    args = parser.parse_args(argv)

    masters_dir = args.masters_dir.resolve()
    expr_sheet_path = args.expr_sheet.resolve()
    repo_root = args.out_repo.resolve()

    front_path = masters_dir / "saber_knight_master_front.png"
    peng_path = masters_dir / "saber_penguin_master.png"
    poses_path = masters_dir / "saber_poses_4grid_master.png"
    actions_path = masters_dir / "saber_actions_4grid_master.png"
    paws_2d_path = masters_dir / "saber_knight_paws_2d_master.png"
    peeking_ledge_path = masters_dir / "saber_knight_peeking_ledge_master.png"
    for p in (front_path, peng_path, poses_path, expr_sheet_path):
        if not p.is_file():
            raise FileNotFoundError(f"Missing required source master image: {p}")

    front_rgb = np.array(Image.open(front_path).convert("RGB"), dtype=np.uint8)
    peng_rgb = np.array(Image.open(peng_path).convert("RGB"), dtype=np.uint8)
    poses_rgb = np.array(Image.open(poses_path).convert("RGB"), dtype=np.uint8)
    expr_rgb = np.array(Image.open(expr_sheet_path).convert("RGB"), dtype=np.uint8)
    actions_rgb = (
        np.array(Image.open(actions_path).convert("RGB"), dtype=np.uint8)
        if actions_path.is_file()
        else None
    )
    paws_2d_rgb = (
        np.array(Image.open(paws_2d_path).convert("RGB"), dtype=np.uint8)
        if paws_2d_path.is_file()
        else None
    )
    peeking_ledge_rgb = (
        np.array(Image.open(peeking_ledge_path).convert("RGB"), dtype=np.uint8)
        if peeking_ledge_path.is_file()
        else None
    )

    print("[1/7] Decomposing Saber front master (Color Unmixing + 5-layer facial stack + ahoge/ribbons)...")
    knight_decomposed = decompose_saber_front(front_rgb, expr_rgb)

    print("[2/7] Decomposing 4 dynamic poses (wave / read / sword / sleep)...")
    poses_data = decompose_poses(poses_rgb)

    actions_decomposed: dict[str, Any] | None = None
    actions_atlas: np.ndarray | None = None
    actions_rects: dict[str, dict[str, int]] | None = None
    if actions_rgb is not None:
        print("[3/7] Decomposing 4 extra workflow actions (leap / command / note / guard + translucent VFX)...")
        actions_decomposed = decompose_actions(actions_rgb)
    else:
        print("[3/7] Skipping extra workflow actions (saber_actions_4grid_master.png not found in masters-dir).")

    print("[4/7] Decomposing standalone star-crown penguin & 2D peeking arms/half-fingers split...")
    penguin_decomposed = decompose_penguin(peng_rgb)
    paws_2d_data: dict[str, np.ndarray] | None = None
    if paws_2d_rgb is not None:
        paws_2d_data = build_knight_paws_2d(paws_2d_rgb)

    peeking_ledge_data: dict[str, Any] | None = None
    if peeking_ledge_rgb is not None:
        print("  [PEEKING-SPLIT] Splitting saber_knight_peeking_ledge_master.png -> peeking_torso (z=6) + half-fingers paws (z=10)...")
        peeking_ledge_data = build_knight_peeking_ledge_split(peeking_ledge_rgb)
        knight_decomposed["sprites"]["peeking_torso"] = (
            peeking_ledge_data["peeking_torso_sprite"],
            peeking_ledge_data["peeking_torso_dst512_rect"],
        )

    print("[5/7] Packing transparent WebP atlases & composing 2D master-art knight mascots + paws...")
    knight_atlas, knight_rects = pack_knight_rig_atlas(knight_decomposed["sprites"])
    poses_atlas, poses_rects = pack_poses_atlas(poses_data)
    if actions_decomposed is not None:
        actions_atlas, actions_rects = pack_actions_atlas(actions_decomposed)
    penguin_atlas, penguin_rects = pack_hero_left_atlas(
        penguin_decomposed["sprites"],
        "penguin_body",
        width=1024,
        height=768,
        pad=8,
    )
    mascots = build_knight_mascots(knight_decomposed, peeking_ledge=peeking_ledge_data)

    saber_dir = repo_root / "assets" / "brand" / "avalon" / "characters" / "saber"
    mascot_dir = repo_root / "assets" / "brand" / "avalon" / "mascot"
    rig_dir = repo_root / "web" / "rig"
    saber_dir.mkdir(parents=True, exist_ok=True)
    mascot_dir.mkdir(parents=True, exist_ok=True)
    rig_dir.mkdir(parents=True, exist_ok=True)

    asset_records: dict[str, dict[str, Any]] = {}

    def _save_webp(rel_path: str, rgba: np.ndarray, max_bytes: int, qualities: tuple[int, ...]) -> None:
        raw, q = encode_clean_webp(rgba, max_bytes=max_bytes, preferred_qualities=qualities)
        target = repo_root / rel_path
        target.write_bytes(raw)
        h_img, w_img = rgba.shape[:2]
        sha = hashlib.sha256(raw).hexdigest()
        asset_records[rel_path] = {
            "dimensions": f"{w_img}x{h_img}",
            "bytes": len(raw),
            "sha256": sha,
            "quality": q,
        }
        print(
            f"  [WEBP] {rel_path}  {w_img}x{h_img}  {len(raw):,} B ({len(raw)/1024:.1f} KiB, q={q}, limit={max_bytes//1024} KiB)"
        )

    _save_webp(
        "assets/brand/avalon/characters/saber/saber-knight-rig-atlas.webp",
        knight_atlas,
        min(MAX_CHAR_WEBP_BYTES, 450 * 1024),
        (98, 96, 94, 92, 90, 88, 84),
    )
    _save_webp(
        "assets/brand/avalon/characters/saber/saber-knight-poses-atlas.webp",
        poses_atlas,
        min(MAX_CHAR_WEBP_BYTES, 500 * 1024),
        (98, 96, 94, 92, 90, 88, 84),
    )
    if actions_atlas is not None:
        _save_webp(
            "assets/brand/avalon/characters/saber/saber-knight-actions-atlas.webp",
            actions_atlas,
            min(MAX_CHAR_WEBP_BYTES, 500 * 1024),
            (98, 96, 94, 92, 90, 88, 85, 82),
        )
    _save_webp(
        "assets/brand/avalon/characters/saber/saber-penguin-rig-atlas.webp",
        penguin_atlas,
        MAX_CHAR_WEBP_BYTES,
        (98, 96, 94, 92, 89, 86),
    )
    _save_webp(
        "assets/brand/avalon/characters/saber/saber-penguin-companion.webp",
        penguin_decomposed["companion_256"],
        MAX_CHAR_WEBP_BYTES,
        (96, 94, 92, 88),
    )
    _save_webp(
        "assets/brand/avalon/characters/saber/saber-knight-reference.webp",
        knight_decomposed["full_rgba"],
        min(MAX_CHAR_WEBP_BYTES, 240 * 1024),
        (96, 94, 92, 90, 88, 86, 82, 78),
    )
    for fname, m_rgba in mascots.items():
        _save_webp(
            f"assets/brand/avalon/mascot/{fname}",
            m_rgba,
            MAX_MASCOT_WEBP_BYTES,
            (96, 94, 92, 90, 88, 85, 82),
        )
    active_paws_512 = (
        peeking_ledge_data["paws_512"]
        if peeking_ledge_data is not None
        else (paws_2d_data["paws_512"] if paws_2d_data is not None else None)
    )
    if active_paws_512 is not None:
        _save_webp(
            "assets/brand/avalon/mascot/saber-mascot-paws.webp",
            active_paws_512,
            min(MAX_MASCOT_WEBP_BYTES, 100 * 1024),
            (96, 94, 92, 90, 88, 85, 82),
        )

    print("[6/7] Writing open-semantic UTF-8 rig spec web/rig/saber-knight-rig.json...")
    rig_spec = build_rig_spec(
        knight_rects,
        knight_decomposed,
        poses_rects,
        poses_data,
        penguin_rects,
        penguin_decomposed,
        actions_rects=actions_rects,
        actions_decomposed=actions_decomposed,
        peeking_ledge=peeking_ledge_data,
    )
    rig_json_path = rig_dir / "saber-knight-rig.json"
    rig_json_bytes = (json.dumps(rig_spec, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    rig_json_path.write_bytes(rig_json_bytes)
    print(f"  [JSON] web/rig/saber-knight-rig.json  {len(rig_json_bytes):,} B ({len(rig_json_bytes)/1024:.1f} KiB)")
    t_hh = float(rig_spec["coordinateSpace"]["targetHeadH"])
    print(f"  [SCALE] idle     : headH={t_hh:6.2f}px  stageScale=1.0000  scaledHeadH={t_hh:6.2f}px (+0.00%)")
    for pname, pspec in rig_spec["poses"].items():
        m = pspec["metrics"]
        err = (float(m["scaledHeadH"]) - t_hh) / t_hh * 100.0
        parts_ids = [pt["id"] for pt in pspec.get("parts", [])]
        print(
            f"  [SCALE] {pname:8s}: headH={m['headH_px']:6.2f}px  stageScale={pspec['stageScale']:.4f}  "
            f"scaledHeadH={m['scaledHeadH']:6.2f}px ({err:+.2f}%)  parts={parts_ids}"
        )

    if args.update_manifest:
        update_asset_manifest(repo_root, asset_records)
        print("  [MANIFEST] Updated assets/brand/avalon/asset-manifest.json")

    if args.export_layers is not None:
        layer_count = export_standalone_layers(
            args.export_layers.resolve(),
            knight_decomposed,
            poses_data,
            penguin_decomposed,
            actions_decomposed=actions_decomposed,
            paws_2d=paws_2d_data,
        )
        print(f"  [LAYERS] Exported {layer_count} standalone transparent PNG layers to {args.export_layers}")

    if args.audit_dir is not None:
        print("[7/7] Generating high-res dual-background verification audit sheets...")
        paws_path = mascot_dir / "saber-mascot-paws.webp"
        paws_rgba = (
            active_paws_512
            if active_paws_512 is not None
            else (np.array(Image.open(paws_path).convert("RGBA"), dtype=np.uint8) if paws_path.is_file() else None)
        )
        audit_paths = generate_audit_sheets(
            args.audit_dir.resolve(),
            front_rgb,
            knight_decomposed,
            poses_data,
            penguin_decomposed,
            mascots,
            paws_rgba=paws_rgba,
            legacy_paws_rgba=paws_2d_data.get("paws_512") if (peeking_ledge_data is not None and paws_2d_data is not None) else (paws_2d_data.get("legacy_paws_512") if paws_2d_data is not None else None),
            actions_decomposed=actions_decomposed,
            rig_spec=rig_spec,
            peeking_ledge=peeking_ledge_data,
        )
        for ap in audit_paths:
            print(f"  [AUDIT] {ap}")

    print("[DONE] Saber 2.5D Starlight Rig assets built deterministically.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
