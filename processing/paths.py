"""Canonical filesystem layout for Beautiful Clouds capture + processing.

Single source of truth for every dated path so the capture host, the
processing host, and any tooling agree on where things live. Self-contained:
the public repo does not depend on any private path library.

Layout
------
  $FRAMES_ROOT/    YYYY-MM-DD/HH/{epoch_ms}_{day|night}.jpg   (captured frames)
  $PROCESSED_ROOT/ YYYY-MM-DD/HH/                              (per-frame work)
                   YYYY-MM-DD/sky_YYYYMMDD_HH.mp4              (hourly videos)
                   days/sky_YYYYMMDD_daily.mp4                 (daily concat)
  $RERENDER_ROOT/  YYYY-MM-DD/                                 (YouTube rerender)

Roots default to ~/skycam-frames, ~/skycam-processed, ~/skycam-rerender and
can be overridden with the SKYCAM_*_DIR environment variables. The historic
"skycam" directory names are kept so existing deployments keep working.

All dated things use a single canonical YYYY-MM-DD key. `canonical_date_key()`
extracts that from any path under any root — used by the retention sweep to
find what's old enough to delete.

Path getters that point to a directory create it as a side effect; callers can
write straight into the returned path without a separate mkdir.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

FRAMES_ROOT = Path(os.environ.get("SKYCAM_FRAMES_DIR",
                                  str(Path.home() / "skycam-frames")))
PROCESSED_ROOT = Path(os.environ.get("SKYCAM_PROCESSED_DIR",
                                     str(Path.home() / "skycam-processed")))
RERENDER_ROOT = Path(os.environ.get("SKYCAM_RERENDER_DIR",
                                    str(Path.home() / "skycam-rerender")))

# Filename prefix used when constructing mp4 names. "sky_*" is historic;
# renaming it would touch S3 keys and any website, so it is kept.
FILE_PREFIX = os.environ.get("CAMERA_NAME", "sky")


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def date_key(when: datetime | None = None) -> str:
    return (when or _now_utc()).strftime("%Y-%m-%d")


def hour_key(when: datetime | None = None) -> str:
    return (when or _now_utc()).strftime("%H")


def frames_hour_dir(when: datetime | None = None) -> Path:
    when = when or _now_utc()
    p = FRAMES_ROOT / date_key(when) / hour_key(when)
    p.mkdir(parents=True, exist_ok=True)
    return p


def frames_hour_dir_for(date: str, hour: str) -> Path:
    p = FRAMES_ROOT / date / hour
    p.mkdir(parents=True, exist_ok=True)
    return p


def processed_hour_dir(date: str, hour: str) -> Path:
    p = PROCESSED_ROOT / date / hour
    p.mkdir(parents=True, exist_ok=True)
    return p


def processed_hourly_mp4(date: str, hour: str) -> Path:
    parent = PROCESSED_ROOT / date
    parent.mkdir(parents=True, exist_ok=True)
    return parent / f"{FILE_PREFIX}_{date.replace('-', '')}_{hour}.mp4"


def processed_daily_mp4(date: str) -> Path:
    parent = PROCESSED_ROOT / date
    parent.mkdir(parents=True, exist_ok=True)
    return parent / f"{FILE_PREFIX}_{date.replace('-', '')}_daily.mp4"


def rerender_dir(date: str) -> Path:
    p = RERENDER_ROOT / date
    p.mkdir(parents=True, exist_ok=True)
    return p


def canonical_date_key(p: Path) -> str | None:
    """Pull a YYYY-MM-DD key from any path under any root."""
    for part in p.parts:
        if len(part) == 10 and part[4] == "-" and part[7] == "-":
            y, m, d = part[:4], part[5:7], part[8:10]
            if y.isdigit() and m.isdigit() and d.isdigit():
                return part
    return None


def retention_roots() -> list[Path]:
    """Roots the retention sweep walks, ordered most-expendable first:
    rerender (final MP4s are also on S3 + YouTube), processed (derivable
    from frames), then frames (the source captures, deleted last)."""
    return [RERENDER_ROOT, PROCESSED_ROOT, FRAMES_ROOT]
