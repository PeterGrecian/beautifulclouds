#!/usr/bin/env python3
"""
processor — Beautiful Clouds live hourly encoder.

Watches the frames directory the uploader writes to, and once an hour is
complete encodes it into an MP4 (sequenced-symlink → ffmpeg image2 → 60 fps),
uploads to S3, and at dusk concatenates the day's day-hours into a single
video for YouTube. Runs on the processing host (any Linux box with ffmpeg).

Per-frame day path:
  - tree-EMA blend (20-frame integer EMA, masked region from
    tree_mask.png) — freezes wind-blown foliage so h.264 can
    compress that region cheaply
  - autocontrast
  - dark-frame substitution: frames with peak<DARK_PEAK_CUTOFF
    become solid black at video resolution (avoids h.264 wrecking
    on amplified sensor noise during dusk/dawn)
  - PIL HH:MM burn-in (bottom-right, no date) via frame_burn

Per-frame night path:
  - rolling mean of up to 5 most-recent night frames (lofi noise
    reduction)
  - 3px Gaussian blur
  - PIL HH:MM burn-in (no date)

YouTube rerender trigger at dusk — detected from the per-frame _day/_night
labels the capture daemon writes. Once DUSK_CONSEC_NIGHT_FRAMES in a row are
_night (and it's past DUSK_EARLIEST_HOUR_UTC), fire rerender_day.py with
--add-music --upload --youtube. Dusk is detected from the scene, not the
wallclock, so it tracks the seasonal swing in day length.

Retention: once per day, after the day's encode + rerender work, the
processor sweeps frames and processed data older than RETAIN_DAYS (default 2)
off disk. This is the only thing that deletes capture/processing data — see
retention.py. Finished hourly + daily videos live on S3 and YouTube, so the
local copies only need to survive long enough to be uploaded.

Signals (handled in the main loop, not the handler itself):
  SIGUSR1 — force-rebuild current + previous hour (overwrites)
  SIGUSR2 — rerender the most recent day that has hourly mp4s
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Queue, Empty

import boto3
import numpy as np
from PIL import Image, ImageFilter, ImageOps
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from frame_burn import burn_frames
from retention import sweep as retention_sweep, RETAIN_DAYS

INCOMING_DIR = Path(os.environ.get("SKYCAM_INCOMING_DIR",
                                   str(Path.home() / "skycam-frames")))
PROCESSED_DIR = Path(os.environ.get("SKYCAM_PROCESSED_DIR",
                                    str(Path.home() / "skycam-processed")))
DAYS_DIR = PROCESSED_DIR / "days"

FPS = int(os.environ.get("FPS", "60"))
MIN_FRAMES_PER_HOUR = int(os.environ.get("MIN_FRAMES_PER_HOUR", "60"))
VIDEO_MAX_W = int(os.environ.get("VIDEO_MAX_W", "1280"))
VIDEO_MAX_H = int(os.environ.get("VIDEO_MAX_H", "720"))
JPEG_QUALITY = int(os.environ.get("JPEG_QUALITY", "85"))
AC_CUTOFF = int(os.environ.get("AC_CUTOFF", "1"))

# Frames with peak brightness below this are noise-only — substituted with
# solid black at video resolution rather than fed through autocontrast,
# which would stretch sensor noise across the full range and wreck h.264.
DARK_PEAK_CUTOFF = int(os.environ.get("DARK_PEAK_CUTOFF", "30"))

# Tree EMA: 20-frame integer-rounded EMA over the masked region
# (mask is greyscale PNG, 0=keep raw, 255=replace with EMA). Freezes
# wind-blown foliage so h.264 can compress that region efficiently.
TREE_MASK_PATH = Path(os.environ.get("TREE_MASK_PATH",
                                     str(Path(__file__).parent / "tree_mask.png")))
TREE_EMA_WINDOW = int(os.environ.get("TREE_EMA_WINDOW", "20"))

# TREE_MASK_MODE = "painted" (default, uses TREE_MASK_PATH) or "auto"
# (per-frame chroma-key of foliage, dilated + feathered). Auto mode
# tracks tree position frame-to-frame so seasonal/lighting changes
# don't require a hand-repaint.
TREE_MASK_MODE = os.environ.get("TREE_MASK_MODE", "painted").lower()
AUTO_MASK_BLUE_MINUS_RED = int(os.environ.get("AUTO_MASK_BLUE_MINUS_RED", "8"))
AUTO_MASK_MAX_VALUE = int(os.environ.get("AUTO_MASK_MAX_VALUE", "90"))
# Mask refresh: rebuild the binary tree silhouette every Nth frame.
AUTO_MASK_REFRESH_EVERY = int(os.environ.get("AUTO_MASK_REFRESH_EVERY", "20"))
# Compute the binary mask at this downsample factor (chroma-key + CC
# all run at reduced res, then upsampled). Speeds up the bottom-anchored
# component step.
AUTO_MASK_DOWNSAMPLE = int(os.environ.get("AUTO_MASK_DOWNSAMPLE", "4"))
# Tree compositing: each tree blob is scaled up (1.10 = +10%) around
# its own centroid and translated diagonally — up + toward frame centre
# — by AUTO_MASK_TRANSLATE_FRAC of frame height (default 2%). The
# enlarged + shifted silhouette is composited over the raw frame using
# the EMA buffer as the pixel source. Replaces the old dilate+feather
# approach: instead of fuzzing the boundary, we hide it under more tree.
AUTO_MASK_SCALE = float(os.environ.get("AUTO_MASK_SCALE", "1.10"))
AUTO_MASK_TRANSLATE_FRAC = float(os.environ.get("AUTO_MASK_TRANSLATE_FRAC", "0.02"))

# Debird: triple-frame darker-than-both detector. Birds/planes get
# replaced by a 50/50 blend of prev/next neighbours before tree-EMA
# and autocontrast run. Costs a 3-frame sliding window.
DEBIRD = os.environ.get("DEBIRD", "0") == "1"
DEBIRD_DARK_THRESH = int(os.environ.get("DEBIRD_DARK_THRESH", "25"))
DEBIRD_MIN_AREA = int(os.environ.get("DEBIRD_MIN_AREA", "12"))
# Default to 50% of the frame (configurable). Anything bigger is sky-wide
# (cloud-edge wash, lens flare drift) and bails as windy at the global
# WINDY_BAIL_FRAC check above. Real birds/planes, even a swooping
# roof-bird filling much of the frame, sit comfortably under 50%.
DEBIRD_MAX_AREA_FRAC = float(os.environ.get("DEBIRD_MAX_AREA_FRAC", "0.5"))
DEBIRD_WINDY_BAIL_FRAC = float(os.environ.get("DEBIRD_WINDY_BAIL_FRAC", "0.01"))
DEBIRD_MURMURATION_BAIL = int(os.environ.get("DEBIRD_MURMURATION_BAIL", "200"))
# Diagnostic side-output. When set, the debird pre-pass writes per-sighting
# crops + a per-frame composite + an index.json into <dir>/birds, and the
# auto-mask path writes a PNG snapshot into <dir>/masks every refresh.
# Empty string disables.
DEBIRD_GALLERY_DIR = os.environ.get("DEBIRD_GALLERY_DIR", "")

# Night denoise: rolling mean of up to N most-recent night frames in the
# same hour, then Gaussian blur. Day frames bypass this entirely.
NIGHT_MEAN_FRAMES = int(os.environ.get("NIGHT_MEAN_FRAMES", "5"))
NIGHT_BLUR_RADIUS = int(os.environ.get("NIGHT_BLUR_RADIUS", "3"))

HOUR_END_GRACE_MIN = int(os.environ.get("HOUR_END_GRACE_MIN", "2"))

# Dusk detector: when the daemon's per-frame state machine has been in
# _night for this many consecutive frames, treat it as real dusk (not a
# transient dark cloud) and fire the YouTube rerender. At 2 s/frame this
# is ~1 min of sustained night. The daemon's own hysteresis is 3 frames;
# we want more margin because dusk only happens once.
DUSK_CONSEC_NIGHT_FRAMES = int(os.environ.get("DUSK_CONSEC_NIGHT_FRAMES", "30"))

# Guard against a freak overcast dawn re-tripping the night state and
# triggering a rerender of a near-empty day. At ~51°N sunrise is never
# later than ~08:00 UTC even at deep midwinter; 12:00 is a safe floor.
# Adjust for your own latitude.
DUSK_EARLIEST_HOUR_UTC = int(os.environ.get("DUSK_EARLIEST_HOUR_UTC", "12"))
ENCODE_TIMER_S = int(os.environ.get("ENCODE_TIMER_S", "60"))

YOUTUBE_UPLOAD = os.environ.get("YOUTUBE_UPLOAD", "1") == "1"
ADD_MUSIC = os.environ.get("ADD_MUSIC", "1") == "1"

# S3 publish. Set S3_BUCKET to your own bucket; there is no default so a
# misconfigured deploy fails loudly rather than writing somewhere unexpected.
CAMERA_NAME = os.environ.get("CAMERA_NAME", "sky")
S3_BUCKET = os.environ.get("S3_BUCKET", "")
S3_PREFIX = os.environ.get("S3_PREFIX", "skycam/videos/")
AWS_REGION = os.environ.get("AWS_REGION", "eu-west-1")

RERENDER_SCRIPT = Path(__file__).parent / "rerender_day.py"

FRAME_RE = re.compile(r"^(\d+)_(?:day|night)(?:_postskip|_interp)?\.jpg$")


def hour_filename(date: str, hour: str) -> str:
    """{cam}_YYYYMMDD_HH.mp4 — sky_20260518_14.mp4 etc."""
    return f"{CAMERA_NAME}_{date.replace('-', '')}_{hour}.mp4"


def day_filename(date: str) -> str:
    """{cam}_YYYYMMDD_daily.mp4."""
    return f"{CAMERA_NAME}_{date.replace('-', '')}_daily.mp4"


def s3_key_for(date: str, fname: str) -> str:
    """videos/YYYY/MM/DD/<filename> — matches skycam key layout."""
    y, m, d = date.split("-")
    return f"{S3_PREFIX}{y}/{m}/{d}/{fname}"


def s3_object_exists(s3, key: str) -> bool:
    try:
        s3.head_object(Bucket=S3_BUCKET, Key=key)
        return True
    except s3.exceptions.ClientError as e:
        if e.response["Error"]["Code"] in ("404", "NoSuchKey"):
            return False
        raise


def s3_upload(s3, local_path: Path, key: str, log: logging.Logger) -> bool:
    try:
        s3.upload_file(str(local_path), S3_BUCKET, key,
                       ExtraArgs={"ContentType": "video/mp4"})
        log.info(f"uploaded -> s3://{S3_BUCKET}/{key} "
                 f"({local_path.stat().st_size // 1024} KB)")
        return True
    except Exception as e:
        log.error(f"upload failed for {key}: {e}")
        return False


def epoch_ms_from_stem(stem: str) -> int | None:
    m = FRAME_RE.match(stem + ".jpg")
    return int(m.group(1)) if m else None


def hour_dir_for(date: str, hour: str) -> Path:
    return INCOMING_DIR / date / hour


def hour_out_path(date: str, hour: str) -> Path:
    return PROCESSED_DIR / date / hour_filename(date, hour)


# ----- per-frame processing -------------------------------------------------

def _load_tree_mask() -> Image.Image | None:
    if not TREE_MASK_PATH.exists():
        return None
    return Image.open(TREE_MASK_PATH).convert("L")


def _auto_tree_mask(raw_arr: np.ndarray) -> np.ndarray:
    """Binary bottom-anchored tree mask, computed at reduced resolution.

    Non-sky = low (B - R) OR low brightness. After CC at downsampled
    resolution, keep only components that touch the bottom edge — trees
    are rooted at the ground, birds are not. No dilate, no feather:
    the encroachment is handled at composite time by scaling + diagonal
    translation per blob, not by fuzzing the boundary.

    Returns (H, W, 1) float32 in {0.0, 1.0}. The downstream blend math
    is unchanged; the consumer treats it as alpha.

    raw_arr is RGB (Image.convert("RGB") -> np.asarray), not BGR.
    """
    H, W = raw_arr.shape[:2]
    r = raw_arr[..., 0].astype(np.int16)
    b = raw_arr[..., 2].astype(np.int16)
    v = raw_arr.max(axis=2)
    non_sky = ((b - r) < AUTO_MASK_BLUE_MINUS_RED) | (v < AUTO_MASK_MAX_VALUE)
    m = (non_sky.astype(np.uint8) * 255)
    img = Image.fromarray(m, mode="L")
    ds = max(1, AUTO_MASK_DOWNSAMPLE)
    if ds > 1:
        img = img.resize((W // ds, H // ds), Image.Resampling.NEAREST)
    arr_ds = np.asarray(img, dtype=np.uint8)
    from scipy.ndimage import label
    labels, _ = label(arr_ds > 0)
    bottom_ids = set(np.unique(labels[-1, :]))
    bottom_ids.discard(0)
    if bottom_ids:
        keep = np.isin(labels, list(bottom_ids))
        arr_ds = np.where(keep, np.uint8(255), np.uint8(0))
    else:
        arr_ds = np.zeros_like(arr_ds)
    img = Image.fromarray(arr_ds, mode="L")
    if ds > 1:
        # NEAREST keeps the silhouette crisp; the composite step
        # produces a 1–2px anti-alias band of its own.
        img = img.resize((W, H), Image.Resampling.NEAREST)
    arr = np.asarray(img, dtype=np.float32) / 255.0
    return arr[..., None]


def _render_tree_sprite(ema_arr: np.ndarray, mask: np.ndarray
                        ) -> tuple[np.ndarray, np.ndarray]:
    """Render a full-frame RGBA sprite of all trees: each blob scaled
    by AUTO_MASK_SCALE around its centroid and translated diagonally
    (up + toward frame centre) by AUTO_MASK_TRANSLATE_FRAC of frame
    height. The drift offset is baked into the sprite at render time —
    per-frame composite just pastes, no per-frame affine.

    Returns (rgb, alpha): rgb (H, W, 3) uint8, alpha (H, W) float32.
    """
    H, W = ema_arr.shape[:2]
    mask2d = (mask[..., 0] > 0.5).astype(np.uint8)
    rgb_out = np.zeros((H, W, 3), dtype=np.uint8)
    a_out = np.zeros((H, W), dtype=np.float32)
    if mask2d.sum() == 0:
        return rgb_out, a_out

    from scipy.ndimage import label, find_objects
    labels, num = label(mask2d)
    if num == 0:
        return rgb_out, a_out

    dy_px = AUTO_MASK_TRANSLATE_FRAC * H
    scale = AUTO_MASK_SCALE
    inv_s = 1.0 / scale
    centre_x = W / 2.0
    slices = find_objects(labels)
    for i, sl in enumerate(slices, start=1):
        if sl is None:
            continue
        ys, xs = np.where(labels[sl] == i)
        if len(ys) == 0:
            continue
        y0, x0 = sl[0].start, sl[1].start
        cx = x0 + xs.mean()
        cy = y0 + ys.mean()
        tx = centre_x - cx
        tx_norm = tx / max(abs(tx), 1.0)
        shift_x = tx_norm * dy_px
        shift_y = -dy_px

        a, b, c = inv_s, 0.0, (-cx - shift_x) * inv_s + cx
        d, e, f = 0.0, inv_s, (-cy - shift_y) * inv_s + cy

        blob_alpha = (labels == i).astype(np.uint8) * 255
        alpha_img = Image.fromarray(blob_alpha, mode="L").transform(
            (W, H), Image.Transform.AFFINE, (a, b, c, d, e, f),
            resample=Image.Resampling.BILINEAR, fillcolor=0)
        rgb_img = Image.fromarray(ema_arr).transform(
            (W, H), Image.Transform.AFFINE, (a, b, c, d, e, f),
            resample=Image.Resampling.NEAREST, fillcolor=0)
        a_arr = np.asarray(alpha_img, dtype=np.float32) / 255.0
        rgb_arr = np.asarray(rgb_img)
        take = a_arr > a_out
        a_out = np.where(take, a_arr, a_out)
        rgb_out = np.where(take[..., None], rgb_arr, rgb_out)
    return rgb_out, a_out


def _composite_sprite(raw_arr: np.ndarray, sprite_rgb: np.ndarray,
                      sprite_alpha: np.ndarray) -> np.ndarray:
    """Paste a pre-rendered RGBA sprite over raw. Pure numpy alpha blend."""
    a = sprite_alpha[..., None]
    out = (raw_arr * (1.0 - a) + sprite_rgb.astype(np.float32) * a)
    return out.clip(0, 255).astype(np.uint8)


def _debird_frame(prev_arr: np.ndarray, cur_arr: np.ndarray,
                  nxt_arr: np.ndarray,
                  tree_mask: np.ndarray | None = None,
                  ) -> tuple[np.ndarray, list[dict]]:
    """Mat birds/planes out of cur using prev/next neighbours.

    Same logic as skycam_debird.py's detect(), reimplemented with
    numpy + PIL (+ scipy.ndimage.label for connected components).
    Operates on RGB uint8 arrays.

    Returns (matted_rgb, sightings). sightings is a list of dicts with
    keys cx, cy, bbox (x, y, w, h), area, dark_delta — empty if no
    birds were found or the frame was bailed (windy/murmuration). If
    bailed, matted_rgb is cur unchanged (better to publish a bird than
    smear the frame).
    """
    g_prev = prev_arr.mean(axis=2).astype(np.int16)
    g_cur = cur_arr.mean(axis=2).astype(np.int16)
    g_nxt = nxt_arr.mean(axis=2).astype(np.int16)
    darker_p = np.clip(g_prev - g_cur, 0, 255).astype(np.uint8)
    darker_n = np.clip(g_nxt - g_cur, 0, 255).astype(np.uint8)
    delta = np.minimum(darker_p, darker_n)

    strong = (delta >= DEBIRD_DARK_THRESH)
    # Exclude tree regions — birds are only sky-side. tree_mask is the
    # same (H, W, 1) float32 [0..1] used by the EMA blend; threshold at
    # 0.1 so feathered edges still count as tree.
    if tree_mask is not None:
        sky = (tree_mask[..., 0] < 0.1)
        strong = strong & sky
    if strong.sum() / strong.size > DEBIRD_WINDY_BAIL_FRAC:
        return cur_arr, []

    from scipy.ndimage import label, find_objects
    labels, num = label(strong)
    if num == 0:
        return cur_arr, []

    # Murmuration bail counts only components big enough to be plausible
    # birds/planes. Single-pixel JPEG-noise specks routinely produce
    # 700+ tiny CCs on a clear-sky frame; counting those would bail on
    # every frame.
    slices = find_objects(labels)
    sightings: list[dict] = []
    kept = np.zeros_like(strong, dtype=np.uint8)
    max_area = int(DEBIRD_MAX_AREA_FRAC * strong.size)
    big_count = 0
    for i, sl in enumerate(slices, start=1):
        if sl is not None and (labels[sl] == i).sum() >= DEBIRD_MIN_AREA:
            big_count += 1
    if big_count > DEBIRD_MURMURATION_BAIL:
        return cur_arr, []

    for i, sl in enumerate(slices, start=1):
        if sl is None:
            continue
        blob = (labels[sl] == i)
        area = int(blob.sum())
        if area < DEBIRD_MIN_AREA or area > max_area:
            continue
        local_delta = delta[sl][blob]
        peak = int(local_delta.max())
        if peak < DEBIRD_DARK_THRESH:
            continue
        y0, y1 = sl[0].start, sl[0].stop
        x0, x1 = sl[1].start, sl[1].stop
        kept[sl][blob] = 255
        ys, xs = np.nonzero(blob)
        cy = int(y0 + ys.mean())
        cx = int(x0 + xs.mean())
        sightings.append({
            "cx": cx, "cy": cy,
            "bbox": [int(x0), int(y0), int(x1 - x0), int(y1 - y0)],
            "area": area,
            "dark_delta": int(local_delta.mean()),
        })

    if not sightings:
        return cur_arr, []

    # Dilate the kept mask hard before feathering, so the bird interior
    # is fully (alpha=1) replaced by the prev/next blend. Without this,
    # the GaussianBlur softens the centre too and the bird ghosts through
    # at ~20% opacity. The feather is then a thin edge band, not a full
    # falloff across the bird.
    matte_img = Image.fromarray(kept, mode="L")
    matte_img = matte_img.filter(ImageFilter.MaxFilter(15))
    matte_img = matte_img.filter(ImageFilter.GaussianBlur(radius=6))
    alpha = (np.asarray(matte_img, dtype=np.float32) / 255.0)[..., None]
    blend = ((prev_arr.astype(np.uint16) + nxt_arr.astype(np.uint16)) // 2).astype(np.uint8)
    out = (cur_arr * (1.0 - alpha) + blend * alpha).astype(np.uint8)
    return out, sightings


def _write_sighting_crop(cur_arr: np.ndarray, s: dict, epoch_ms: int,
                         out_dir: Path) -> None:
    x, y, w, h = s["bbox"]
    H, W = cur_arr.shape[:2]
    pad = 40
    x0 = max(0, x - pad); y0 = max(0, y - pad)
    x1 = min(W, x + w + pad); y1 = min(H, y + h + pad)
    crop = cur_arr[y0:y1, x0:x1]
    Image.fromarray(crop).save(
        out_dir / f"{epoch_ms}_{s['cx']}_{s['cy']}.jpg",
        "JPEG", quality=88)


def _write_frame_composite(cur_arr: np.ndarray, sightings: list[dict],
                           epoch_ms: int, out_dir: Path) -> None:
    """Dimmed background with each sighting bbox highlighted at full brightness."""
    H, W = cur_arr.shape[:2]
    composite = (cur_arr.astype(np.uint16) * 25 // 100).astype(np.uint8)
    pad = 40
    for s in sightings:
        bx, by, bw, bh = s["bbox"]
        x0 = max(0, bx - pad); y0 = max(0, by - pad)
        x1 = min(W, bx + bw + pad); y1 = min(H, by + bh + pad)
        composite[y0:y1, x0:x1] = cur_arr[y0:y1, x0:x1]
    img = Image.fromarray(composite)
    # Red rectangles via PIL ImageDraw.
    from PIL import ImageDraw
    draw = ImageDraw.Draw(img)
    for s in sightings:
        bx, by, bw, bh = s["bbox"]
        draw.rectangle([bx, by, bx + bw, by + bh], outline=(255, 0, 0), width=2)
    img.save(out_dir / f"{epoch_ms}_composite.jpg", "JPEG", quality=78)


def _resize_tree_mask(mask_src: Image.Image | None, shape: tuple) -> np.ndarray | None:
    """Resize the mask to match frame (H, W, 3) shape. Returns (H, W, 1) float32."""
    if mask_src is None:
        return None
    h, w = shape[:2]
    m = mask_src.resize((w, h), Image.Resampling.LANCZOS)
    arr = np.asarray(m, dtype=np.float32) / 255.0
    return arr[..., None]


def _process_one_frame(raw_path: Path, out_path: Path,
                       tree_state: dict, log: logging.Logger,
                       preloaded_arr: np.ndarray | None = None) -> bool:
    """Read raw → apply tree-EMA + autocontrast (or night denoise) → save.

    tree_state carries `mask_src`, `mask`, and `ema` across frames in the
    same hour. Caller resets it per hour.

    preloaded_arr: if given, skip the disk read and use this RGB uint8
    array as the raw frame. Used by the debird pre-pass which has
    already loaded + matted the frame.
    """
    is_night = "_night" in raw_path.stem
    if preloaded_arr is not None:
        raw_arr = preloaded_arr
        img = Image.fromarray(raw_arr)
    else:
        try:
            img = Image.open(raw_path).convert("RGB")
        except Exception as e:
            log.warning(f"  skip {raw_path.name}: {e}")
            return False
        raw_arr = np.asarray(img)

    if is_night:
        # Rolling mean of up to NIGHT_MEAN_FRAMES most-recent night
        # frames already on disk in the same hour, ending at this frame.
        night_frames = sorted(raw_path.parent.glob("*_night*.jpg"))
        night_frames = [p for p in night_frames if p.name <= raw_path.name][-NIGHT_MEAN_FRAMES:]
        if len(night_frames) > 1:
            acc = np.zeros_like(raw_arr, dtype=np.float64)
            for p in night_frames:
                try:
                    acc += np.asarray(Image.open(p).convert("RGB"), dtype=np.float64)
                except Exception:
                    pass
            raw_arr = (acc / len(night_frames)).astype(np.uint8)
        blurred = Image.fromarray(raw_arr).filter(ImageFilter.GaussianBlur(radius=NIGHT_BLUR_RADIUS))
        blurred.save(out_path, "JPEG", quality=JPEG_QUALITY)
        return True

    # Day path. Reject near-black noisy frames first.
    peak = int(raw_arr.max()) if raw_arr.size else 0
    if peak < DARK_PEAK_CUTOFF:
        Image.new("RGB", (VIDEO_MAX_W, VIDEO_MAX_H), (0, 0, 0)).save(
            out_path, "JPEG", quality=JPEG_QUALITY)
        return True

    # Tree-EMA blend over the masked region. Mask source depends on mode:
    #   painted: one-time load from TREE_MASK_PATH (resized lazily).
    #   auto:    chroma-key recomputed every AUTO_MASK_REFRESH_EVERY frames
    #            and cached in tree_state. With heavy feathering the cached
    #            mask is visually indistinguishable from per-frame.
    if TREE_MASK_MODE == "auto":
        n_since = tree_state.get("auto_n_since_refresh", 1_000_000)
        cached = tree_state.get("mask")
        need_refresh = cached is None or n_since >= AUTO_MASK_REFRESH_EVERY
        if need_refresh:
            tree_state["mask"] = _auto_tree_mask(raw_arr)
            tree_state["auto_n_since_refresh"] = 0
            gd = tree_state.get("gallery_masks_dir")
            if gd is not None:
                m8 = (tree_state["mask"][..., 0] * 255.0).clip(0, 255).astype(np.uint8)
                ems = epoch_ms_from_stem(raw_path.stem)
                if ems is not None:
                    Image.fromarray(m8, mode="L").save(
                        Path(gd) / f"{ems}_mask.png")
        else:
            tree_state["auto_n_since_refresh"] = n_since + 1
        mask = tree_state["mask"]
    else:
        if tree_state.get("mask") is None and tree_state.get("mask_src") is not None:
            tree_state["mask"] = _resize_tree_mask(tree_state["mask_src"], raw_arr.shape)
        mask = tree_state.get("mask")

    if mask is not None:
        frame16 = raw_arr.astype(np.uint16)
        ema = tree_state.get("ema")
        if ema is None:
            ema = frame16.copy()
        else:
            n = TREE_EMA_WINDOW
            ema = (ema * (n - 1) + frame16 + n // 2) // n
        tree_state["ema"] = ema
        if TREE_MASK_MODE == "auto":
            # Render new tree sprite at every refresh; lerp between the
            # previous sprite and the new one over the AUTO_MASK_REFRESH_EVERY
            # frames in between. Per-frame cost is a numpy lerp + paste,
            # not a fresh affine transform.
            ema_u8 = ema.astype(np.uint8)
            if need_refresh:
                rgb_new, a_new = _render_tree_sprite(ema_u8, mask)
                tree_state["sprite_prev_rgb"] = tree_state.get("sprite_next_rgb", rgb_new)
                tree_state["sprite_prev_alpha"] = tree_state.get("sprite_next_alpha", a_new)
                tree_state["sprite_next_rgb"] = rgb_new
                tree_state["sprite_next_alpha"] = a_new
            n = max(1, AUTO_MASK_REFRESH_EVERY)
            t = min(1.0, tree_state["auto_n_since_refresh"] / n)
            rgb_p = tree_state["sprite_prev_rgb"].astype(np.float32)
            rgb_n = tree_state["sprite_next_rgb"].astype(np.float32)
            a_p = tree_state["sprite_prev_alpha"]
            a_n = tree_state["sprite_next_alpha"]
            sprite_rgb = ((1 - t) * rgb_p + t * rgb_n).astype(np.uint8)
            sprite_alpha = (1 - t) * a_p + t * a_n
            composed = _composite_sprite(raw_arr, sprite_rgb, sprite_alpha)
            img = Image.fromarray(composed)
        else:
            ema_f = ema.astype(np.float32)
            blended = ema_f * mask + raw_arr.astype(np.float32) * (1.0 - mask)
            img = Image.fromarray(blended.astype(np.uint8))

    ImageOps.autocontrast(img, cutoff=AC_CUTOFF).save(out_path, "JPEG", quality=JPEG_QUALITY)
    return True


def parse_hour_dir(p: Path) -> tuple[str, str] | None:
    """Return (date, hour) for paths like .../YYYY-MM-DD/HH; else None."""
    if not p.is_dir():
        return None
    try:
        hour = p.name
        date = p.parent.name
        if len(hour) == 2 and hour.isdigit() and len(date) == 10 and date[4] == "-":
            return date, hour
    except Exception:
        pass
    return None


def encode_hour(date: str, hour: str, log: logging.Logger, force: bool,
                s3=None) -> bool:
    """Encode an hour and upload to S3. Idempotent unless force=True.

    Normal tick (force=False): if S3 already has the hour, skip both
    encode and upload (cheap head-object check). If S3 lacks it but the
    local file exists, just (re)upload. Otherwise encode then upload.

    SIGUSR1 (force=True): encode unconditionally, upload unconditionally
    (overwrite). This is the "I changed something, republish" path.
    """
    frame_dir = hour_dir_for(date, hour)
    out_path = hour_out_path(date, hour)
    key = s3_key_for(date, hour_filename(date, hour))

    if not frame_dir.is_dir():
        log.debug(f"encode_hour: no source dir {frame_dir}")
        return False

    if not force and s3 is not None:
        try:
            if s3_object_exists(s3, key):
                log.debug(f"encode_hour: s3://{S3_BUCKET}/{key} exists, skip")
                return False
        except Exception as e:
            log.warning(f"S3 head failed for {key}: {e}; proceeding")

    if out_path.exists() and not force:
        # Local exists; S3 doesn't (we checked above). Just upload.
        if s3 is not None:
            s3_upload(s3, out_path, key, log)
        return True

    # Accept either *_day or *_night within the same hour dir. The night
    # path branches inside _process_one_frame per file.
    frames = sorted(p for p in frame_dir.iterdir() if FRAME_RE.match(p.name))
    if len(frames) < MIN_FRAMES_PER_HOUR:
        log.info(f"encode_hour {date}/{hour}: only {len(frames)} frames "
                 f"(<{MIN_FRAMES_PER_HOUR}), skip")
        return False

    epochs_ms: list[int] = []
    for p in frames:
        e = epoch_ms_from_stem(p.stem)
        if e is None:
            log.warning(f"unparseable frame name: {p.name}")
            continue
        epochs_ms.append(e)
    if len(epochs_ms) < MIN_FRAMES_PER_HOUR:
        return False

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_suffix(".mp4.partial")
    real_span_s = (epochs_ms[-1] - epochs_ms[0]) / 1000.0
    target_s = len(frames) / FPS
    log.info(f"encode_hour {date}/{hour}: {len(frames)} frames, "
             f"{real_span_s:.0f}s real -> {target_s:.1f}s video @ {FPS}fps")

    # Two-stage encode:
    #   1. Per-frame processing → proc/<orig name>.jpg
    #      (tree-EMA + autocontrast for day; rolling-mean + blur for night)
    #   2. Burn HH:MM into burn/<orig name>.jpg
    #   3. Sequenced symlinks burn/00000001.jpg → stage/, fed to ffmpeg
    #      image2 demuxer at FPS. One source frame = one output frame.
    stage_root = Path(tempfile.mkdtemp(prefix=f"enc_{date}_{hour}_",
                                       dir=str(out_path.parent)))
    proc_dir = stage_root / "proc"
    burn_dir = stage_root / "burn"
    seq_dir  = stage_root / "seq"
    proc_dir.mkdir()
    burn_dir.mkdir()
    seq_dir.mkdir()
    try:
        mask_src = _load_tree_mask() if TREE_MASK_MODE == "painted" else None
        tree_state: dict = {"mask_src": mask_src, "mask": None, "ema": None}
        gallery_root = Path(DEBIRD_GALLERY_DIR) if DEBIRD_GALLERY_DIR else None
        birds_dir = masks_dir = None
        manifest = None
        if gallery_root is not None:
            birds_dir = gallery_root / "birds"
            masks_dir = gallery_root / "masks"
            birds_dir.mkdir(parents=True, exist_ok=True)
            masks_dir.mkdir(parents=True, exist_ok=True)
            tree_state["gallery_masks_dir"] = str(masks_dir)
            manifest = (birds_dir / "index.json").open("w")
        log.info(f"  tree mask mode={TREE_MASK_MODE} debird={DEBIRD} "
                 f"gallery={gallery_root}")
        proc_paths: list[Path] = []
        t_proc_start = time.time()

        if DEBIRD:
            # Sliding 3-frame window over day frames; matted RGB is
            # handed to _process_one_frame as preloaded_arr. Night
            # frames and the first/last day frame pass through with no
            # debirding (no prev or no next neighbour).
            cache: dict[Path, np.ndarray] = {}

            def load(p: Path) -> np.ndarray | None:
                a = cache.get(p)
                if a is not None:
                    return a
                try:
                    a = np.asarray(Image.open(p).convert("RGB"))
                except Exception as e:
                    log.warning(f"  skip {p.name}: {e}")
                    return None
                cache[p] = a
                # Keep only last few entries.
                if len(cache) > 4:
                    cache.pop(next(iter(cache)))
                return a

            day_indices = [i for i, p in enumerate(frames)
                           if "_night" not in p.stem]
            day_set = set(day_indices)
            # Map day-frame index -> position in day_indices (for prev/next lookup)
            day_pos = {idx: pos for pos, idx in enumerate(day_indices)}

            for i, p in enumerate(frames):
                out = proc_dir / p.name
                if i not in day_set:
                    if _process_one_frame(p, out, tree_state, log):
                        proc_paths.append(out)
                    continue
                pos = day_pos[i]
                if pos == 0 or pos == len(day_indices) - 1:
                    if _process_one_frame(p, out, tree_state, log):
                        proc_paths.append(out)
                    continue
                prev_p = frames[day_indices[pos - 1]]
                nxt_p = frames[day_indices[pos + 1]]
                prev_arr = load(prev_p)
                cur_arr = load(p)
                nxt_arr = load(nxt_p)
                if prev_arr is None or cur_arr is None or nxt_arr is None:
                    if _process_one_frame(p, out, tree_state, log):
                        proc_paths.append(out)
                    continue
                if prev_arr.shape != cur_arr.shape or nxt_arr.shape != cur_arr.shape:
                    if _process_one_frame(p, out, tree_state, log):
                        proc_paths.append(out)
                    continue
                # Compute (or recall) a tree mask to gate the bird
                # detector. Auto: chroma-key from cur. Painted: the
                # static mask (resized lazily inside _process_one_frame).
                if TREE_MASK_MODE == "auto":
                    debird_tree_mask = _auto_tree_mask(cur_arr)
                elif tree_state.get("mask_src") is not None:
                    if tree_state.get("mask") is None:
                        tree_state["mask"] = _resize_tree_mask(
                            tree_state["mask_src"], cur_arr.shape)
                    debird_tree_mask = tree_state["mask"]
                else:
                    debird_tree_mask = None
                matted, sightings = _debird_frame(prev_arr, cur_arr, nxt_arr,
                                                   tree_mask=debird_tree_mask)
                if sightings and birds_dir is not None:
                    ems = epoch_ms_from_stem(p.stem)
                    if ems is not None:
                        _write_frame_composite(cur_arr, sightings, ems, birds_dir)
                        for s in sightings:
                            _write_sighting_crop(cur_arr, s, ems, birds_dir)
                            rec = {"epoch_ms": ems, **s}
                            import json as _json
                            manifest.write(_json.dumps(rec) + "\n")
                if _process_one_frame(p, out, tree_state, log,
                                      preloaded_arr=matted):
                    proc_paths.append(out)
        else:
            for p in frames:
                out = proc_dir / p.name
                if _process_one_frame(p, out, tree_state, log):
                    proc_paths.append(out)
        if manifest is not None:
            manifest.close()
        log.info(f"  per-frame: {len(proc_paths)}/{len(frames)} processed "
                 f"in {time.time()-t_proc_start:.1f}s")
        if len(proc_paths) < MIN_FRAMES_PER_HOUR:
            log.warning(f"encode_hour {date}/{hour}: too few processed; abort")
            return False

        # PIL HH:MM burn-in (no date, bottom-right).
        burn_frames(proc_paths, burn_dir, video_w=VIDEO_MAX_W, time_only=True)
        burned = sorted(burn_dir.iterdir())

        for i, p in enumerate(burned, start=1):
            os.symlink(p.resolve(), seq_dir / f"{i:08d}.jpg")

        # No scale/pad: the daemon now captures at the final output
        # resolution (1296×728 from binned mode + top-16:9 ScalerCrop).
        # Resizing here would defeat the FOV gain.
        cmd = [
            "nice", "-n", "10",
            "ffmpeg", "-y",
            "-framerate", str(FPS),
            "-i", str(seq_dir / "%08d.jpg"),
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            # crf 22 was blocky in the dark night-sky gradients (smooth
            # low-luma areas are where x264 blocks hardest). Drop to 18 for
            # noticeably cleaner gradients (~1.5x file size, fine for hourly
            # skycam) and lift aq-strength so bits go to the flat dark sky.
            "-preset", "medium", "-crf", "18",
            "-x264-params", "aq-mode=3:aq-strength=1.2",
            "-movflags", "+faststart",
            "-f", "mp4", str(tmp_out),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)

    if result.returncode != 0:
        log.error(f"ffmpeg failed for {date}/{hour}: {result.stderr[-500:]}")
        tmp_out.unlink(missing_ok=True)
        return False

    os.replace(tmp_out, out_path)
    log.info(f"encode_hour {date}/{hour}: wrote {out_path.name} "
             f"({out_path.stat().st_size // 1024} KB)")
    if s3 is not None:
        s3_upload(s3, out_path, key, log)
    return True


def rerender_day(date: str, log: logging.Logger, s3=None) -> bool:
    """Concat the day's hourly mp4s into one. Optional music; YouTube off by default."""
    day_dir = PROCESSED_DIR / date
    if not day_dir.is_dir():
        log.warning(f"rerender_day {date}: no processed dir")
        return False
    hour_pattern = f"{CAMERA_NAME}_{date.replace('-', '')}_[0-2][0-9].mp4"
    hourlies = sorted(day_dir.glob(hour_pattern))
    if not hourlies:
        log.warning(f"rerender_day {date}: no hourly mp4s matching "
                    f"{hour_pattern} in {day_dir}")
        return False

    DAYS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = DAYS_DIR / day_filename(date)
    list_file = day_dir / f".concat_{date}.txt"
    list_file.write_text("\n".join(f"file '{p.resolve()}'" for p in hourlies) + "\n")

    tmp_out = out_path.with_suffix(".mp4.partial")
    cmd = [
        "nice", "-n", "10",
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-c", "copy", "-movflags", "+faststart",
        "-f", "mp4", str(tmp_out),
    ]
    log.info(f"rerender_day {date}: concatenating {len(hourlies)} hourlies")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    finally:
        list_file.unlink(missing_ok=True)
    if result.returncode != 0:
        log.error(f"day concat failed: {result.stderr[-500:]}")
        tmp_out.unlink(missing_ok=True)
        return False
    os.replace(tmp_out, out_path)
    log.info(f"rerender_day {date}: wrote {out_path} "
             f"({out_path.stat().st_size // (1024*1024)} MB)")
    if s3 is not None:
        s3_upload(s3, out_path, s3_key_for(date, day_filename(date)), log)

    # YouTube path: delegate to rerender_cloudcam_day.py which downloads
    # the day's hourlies from S3, mixes music in, uploads to a separate
    # rerender prefix and pushes to YouTube. Fire-and-forget; the
    # processor mustn't block on the YouTube API.
    if YOUTUBE_UPLOAD or ADD_MUSIC:
        if not RERENDER_SCRIPT.exists():
            log.warning(f"rerender_day {date}: {RERENDER_SCRIPT} missing; skip YouTube")
        else:
            args = [sys.executable, str(RERENDER_SCRIPT), "--date", date]
            if ADD_MUSIC:
                args.append("--add-music")
            if YOUTUBE_UPLOAD:
                args.extend(["--upload", "--youtube"])
            log.info(f"rerender_day {date}: spawning {' '.join(args[1:])}")
            try:
                subprocess.Popen(args, start_new_session=True)
            except Exception as e:
                log.error(f"failed to spawn rerender: {e}")
    return True


class FrameWatcher(FileSystemEventHandler):
    """Cheap inotify: just kicks the main loop's queue so we don't poll."""
    def __init__(self, kick: Queue):
        self.kick = kick

    def on_created(self, event):
        if event.is_directory:
            return
        name = os.path.basename(event.src_path)
        if FRAME_RE.match(name):
            try:
                self.kick.put_nowait(event.src_path)
            except Exception:
                pass


class CameraProcessor:
    def __init__(self):
        self.log = self._setup_logging()
        self.kick: Queue = Queue(maxsize=10000)
        self.running = True
        self.rebuild_hour_pending = False
        self.rerender_day_pending = False
        self.last_seen_epoch_ms: int | None = None

        INCOMING_DIR.mkdir(parents=True, exist_ok=True)
        PROCESSED_DIR.mkdir(parents=True, exist_ok=True)
        self.s3 = boto3.client("s3", region_name=AWS_REGION)

    def _setup_logging(self) -> logging.Logger:
        log = logging.getLogger("processor")
        log.setLevel(logging.INFO)
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(h)
        return log

    def _install_signals(self):
        def stop(_s, _f):
            self.running = False
        def usr1(_s, _f):
            self.rebuild_hour_pending = True
        def usr2(_s, _f):
            self.rerender_day_pending = True
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGUSR1, usr1)
        signal.signal(signal.SIGUSR2, usr2)

    def _now_utc(self) -> datetime:
        return datetime.now(timezone.utc)

    def _previous_hour_dt(self, now: datetime) -> datetime:
        return (now - timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)

    def _hour_complete_tick(self):
        """At HH:HOUR_END_GRACE_MIN, encode the just-completed hour if not yet done."""
        now = self._now_utc()
        if now.minute < HOUR_END_GRACE_MIN:
            return
        prev = self._previous_hour_dt(now)
        date = prev.date().isoformat()
        hour = f"{prev.hour:02d}"
        out = hour_out_path(date, hour)
        if out.exists():
            return
        encode_hour(date, hour, self.log, force=False, s3=self.s3)

    def _recent_frames(self, date_dir: Path, n: int) -> list[Path]:
        """Return up to n most-recent frame paths under date_dir, newest last.

        Scans hour dirs newest-first and stops once we have n frames.
        Frames are ordered by filename (epoch_ms prefix → chronological)."""
        out: list[Path] = []
        if not date_dir.is_dir():
            return out
        hours = sorted((p for p in date_dir.iterdir()
                        if p.is_dir() and p.name.isdigit()),
                       reverse=True)
        for h in hours:
            frames = sorted(p for p in h.iterdir() if FRAME_RE.match(p.name))
            out = frames + out
            if len(out) >= n:
                break
        return out[-n:]

    def _dusk_tick(self):
        """Fire the day rerender once the per-frame state machine has been
        in _night for DUSK_CONSEC_NIGHT_FRAMES in a row. Driven by what the
        capture daemon actually decided about the scene, not wallclock — so it
        tracks the seasonal swing in day length rather than a fixed time.

        Once the day's rerender succeeds, the day is fully encoded and
        uploaded, so this is also where the daily retention sweep runs. The
        per-day marker makes both happen exactly once per day."""
        now = self._now_utc()
        if now.hour < DUSK_EARLIEST_HOUR_UTC:
            return
        date = now.date().isoformat()
        marker = PROCESSED_DIR / f".day_rerender_{date}"
        if marker.exists():
            return
        frames = self._recent_frames(INCOMING_DIR / date, DUSK_CONSEC_NIGHT_FRAMES)
        if len(frames) < DUSK_CONSEC_NIGHT_FRAMES:
            return
        if not all("_night" in p.stem for p in frames):
            return
        self.log.info(
            f"dusk detected: last {DUSK_CONSEC_NIGHT_FRAMES} frames are _night"
            f" → rerender {date}"
        )
        if rerender_day(date, self.log, s3=self.s3):
            marker.touch()
            # The day is encoded + uploaded; reclaim disk from old days.
            self._run_retention()

    def _run_retention(self):
        """Sweep frames + processed data older than RETAIN_DAYS off disk.

        Idempotent within a UTC day via a per-day marker, so it's safe to
        call from both the dusk path (right after the day's rerender) and
        the wallclock fallback (in case dusk is never detected). This is the
        only thing that deletes capture/processing data."""
        today = self._now_utc().date().isoformat()
        marker = PROCESSED_DIR / f".retention_{today}"
        if marker.exists():
            return
        try:
            n = retention_sweep(log=self.log)
            self.log.info(f"retention: swept {n} dated dir(s) "
                          f"(keeping last {RETAIN_DAYS} days)")
            marker.touch()
        except Exception:
            self.log.exception("retention sweep failed")

    def _handle_signals(self):
        if self.rebuild_hour_pending:
            self.rebuild_hour_pending = False
            now = self._now_utc()
            for offset in (1, 0):  # previous hour, then current
                t = (now - timedelta(hours=offset)).replace(
                    minute=0, second=0, microsecond=0)
                date = t.date().isoformat()
                hour = f"{t.hour:02d}"
                self.log.info(f"SIGUSR1: force-encode {date}/{hour}")
                encode_hour(date, hour, self.log, force=True, s3=self.s3)
        if self.rerender_day_pending:
            self.rerender_day_pending = False
            # For ad-hoc SIGUSR2: prefer today if it has any hourlies,
            # otherwise the most recent prior day with hourlies.
            today = self._now_utc().date().isoformat()
            candidates = [today]
            for offset in range(1, 8):
                candidates.append(
                    (self._now_utc().date() - timedelta(days=offset)).isoformat()
                )
            date = next(
                (d for d in candidates
                 if (PROCESSED_DIR / d).is_dir()
                 and any((PROCESSED_DIR / d).glob("*.mp4"))),
                None,
            )
            if date is None:
                self.log.warning("SIGUSR2: no processed hourlies anywhere; nothing to rerender")
            else:
                marker = PROCESSED_DIR / f".day_rerender_{date}"
                marker.unlink(missing_ok=True)
                self.log.info(f"SIGUSR2: rerender day {date}")
                if rerender_day(date, self.log, s3=self.s3):
                    marker.touch()

    def run(self) -> int:
        self._install_signals()
        observer = Observer()
        observer.schedule(FrameWatcher(self.kick), str(INCOMING_DIR), recursive=True)
        observer.start()
        self.log.info(
            f"skycam_processor up: in={INCOMING_DIR} out={PROCESSED_DIR} "
            f"camera={CAMERA_NAME} bucket={S3_BUCKET} prefix={S3_PREFIX} "
            f"fps={FPS} dusk_consec_night={DUSK_CONSEC_NIGHT_FRAMES} "
            f"dusk_earliest_utc={DUSK_EARLIEST_HOUR_UTC}h "
            f"grace={HOUR_END_GRACE_MIN}min "
            f"youtube={YOUTUBE_UPLOAD} music={ADD_MUSIC}"
        )
        last_tick = 0.0
        try:
            while self.running:
                # Drain inotify kicks (just keeps the loop responsive; we
                # don't act per-frame). Block briefly so we don't spin.
                try:
                    self.kick.get(timeout=1.0)
                    while True:
                        self.kick.get_nowait()
                except Empty:
                    pass

                self._handle_signals()

                now = time.time()
                if now - last_tick >= ENCODE_TIMER_S:
                    last_tick = now
                    try:
                        self._hour_complete_tick()
                        self._dusk_tick()
                        # Wallclock fallback: if dusk was never detected
                        # today (e.g. a camera that never goes dark, or a
                        # missed transition), still reclaim disk once we're
                        # safely past the day's encode window. The shared
                        # per-day marker means this is a no-op when the dusk
                        # path already swept.
                        if self._now_utc().hour >= DUSK_EARLIEST_HOUR_UTC:
                            self._run_retention()
                    except Exception:
                        self.log.exception("tick failed")
        finally:
            observer.stop()
            observer.join(timeout=5)
            self.log.info("processor stopped")
        return 0


def main() -> int:
    return CameraProcessor().run()


if __name__ == "__main__":
    sys.exit(main())
