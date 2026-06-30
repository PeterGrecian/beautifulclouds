#!/usr/bin/env python3
"""
Day YouTube rerender.

Stream-copies the day-dominant hourly MP4s already in S3 under
$S3_VIDEOS_PREFIX/YYYY/MM/DD/, concatenates them into a full-day video,
optionally adds ambient music, and uploads to S3 + YouTube.

No re-encoding. The live encoder (processor.py) does the heavy per-frame
work; this script just selects the day hours and glues them together.

Day-hour predicate: the frames hour dir has ≥ MIN_FRAMES_PER_HOUR
`*_day*.jpg` frames AND zero `*_night*.jpg` frames. Pure-day hours
only — boundary hours (dawn/dusk, where the daemon's state machine
flipped mid-hour) are excluded so the YouTube video doesn't open or
close with high-gain noisy night-denoise frames. Dawn/dusk frames
still live in the per-hour MP4s for the curious; the YouTube cut is
the crisp-impact version.

Triggered automatically by the processor at dusk each evening, or run by
hand:

  python3 rerender_day.py --date 2026-05-10 --upload --youtube
"""

import argparse
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import boto3

from paths import FRAMES_ROOT, rerender_dir

# select_music lives in the sibling youtube/ package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "youtube"))

# Set S3_BUCKET to your own bucket; there is no default so a misconfigured
# deploy fails loudly rather than writing somewhere unexpected.
S3_BUCKET      = os.environ.get("S3_BUCKET",           "")
S3_VIDEOS_PREFIX   = os.environ.get("S3_VIDEOS_PREFIX",   "skycam/videos/")
S3_RERENDER_PREFIX = os.environ.get("S3_RERENDER_PREFIX", "skycam/rerender/")
CAMERA_NAME    = os.environ.get("CAMERA_NAME",         "sky")

# Human-facing location text for the YouTube title/description. Set these
# to your own location.
LOCATION_NAME  = os.environ.get("LOCATION_NAME",  "the sky")
YT_TITLE_FMT   = os.environ.get("YT_TITLE_FMT",   "Sky timelapse — %-d %b %Y")

MUSIC_PATH   = Path.home() / "Downloads" / "music.mp3"
MUSIC_VOLUME = 0.15
MIN_FRAMES_PER_HOUR = 100

log = logging.getLogger("rerender")


def day_hours(frames_date_dir: Path) -> list[str]:
    """Return hour names (e.g. '14') under frames_date_dir that are
    pure-day hours: ≥ MIN_FRAMES_PER_HOUR `_day` frames and zero
    `_night` frames. Boundary hours (dawn/dusk) are excluded — they
    contain night-denoise output that looks noisy and high-gain next
    to clean day frames, which causes day↔night flashing and an early
    "weird" start to the YouTube cut.

    The daemon labels frames per-frame via its state machine; we trust
    those labels rather than re-deriving from EXIF."""
    out = []
    if not frames_date_dir.is_dir():
        return out
    for h in sorted(frames_date_dir.iterdir()):
        if not (h.is_dir() and h.name.isdigit()):
            continue
        n_day   = sum(1 for _ in h.glob("*_day*.jpg"))
        n_night = sum(1 for _ in h.glob("*_night*.jpg"))
        if n_night > 0:
            log.info(f"  hour {h.name}: {n_day} day + {n_night} night → skip (boundary)")
            continue
        if n_day < MIN_FRAMES_PER_HOUR:
            log.info(f"  hour {h.name}: only {n_day} day frames (<{MIN_FRAMES_PER_HOUR}) → skip")
            continue
        log.info(f"  hour {h.name}: {n_day} day → keep")
        out.append(h.name)
    return out


_s3 = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "eu-west-1"))


def s3_download(key: str, dst: Path) -> bool:
    try:
        _s3.download_file(S3_BUCKET, key, str(dst))
        return True
    except Exception as e:
        log.error(f"  download failed: {e}")
        return False


def s3_upload(local: Path, key: str, dry_run: bool):
    if dry_run:
        log.info(f"  [dry-run] would upload {local.name} → s3://{S3_BUCKET}/{key}")
        return
    try:
        _s3.upload_file(str(local), S3_BUCKET, key,
                        ExtraArgs={"ContentType": "video/mp4"})
        log.info(f"  uploaded → s3://{S3_BUCKET}/{key}")
    except Exception as e:
        log.error(f"  upload failed: {e}")


def concat_videos(hourly_paths: list[Path], out_path: Path) -> bool:
    """Stream-copy concat. Inputs must share codec/format — they do, all
    built by the same live encoder with the same libx264 settings."""
    list_file = out_path.parent / "concat_list.txt"
    list_file.write_text("\n".join(f"file '{p.resolve()}'" for p in hourly_paths) + "\n")
    cmd = ["ffmpeg", "-y", "-f", "concat", "-safe", "0",
           "-i", str(list_file), "-c", "copy",
           "-movflags", "+faststart", str(out_path)]
    res = subprocess.run(cmd, capture_output=True)
    list_file.unlink(missing_ok=True)
    if res.returncode != 0:
        log.error(f"ffmpeg concat failed: {res.stderr.decode()[-500:]}")
        return False
    return True


def add_music_to_video(video_path: Path, music_path: Path, output_path: Path) -> bool:
    cmd = [
        "ffmpeg", "-y",
        "-i", str(video_path),
        "-stream_loop", "-1", "-i", str(music_path),
        "-shortest",
        "-filter_complex", f"[1:a]volume={MUSIC_VOLUME}[a]",
        "-map", "0:v", "-map", "[a]",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
        str(output_path)
    ]
    log.info(f"  adding music to {video_path.name}…")
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode != 0:
        log.error(f"  ffmpeg music mix failed: {res.stderr.decode()[-500:]}")
        return False
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--date", default=None,
                    help="UTC date YYYY-MM-DD (default: today UTC)")
    ap.add_argument("--upload", action="store_true",
                    help="Upload to S3 under skycam/rerender/")
    ap.add_argument("--dry-run-upload", action="store_true",
                    help="Print upload commands but don't run them")
    ap.add_argument("--add-music", action="store_true",
                    help="Add random ambient music to the day video")
    ap.add_argument("--youtube", action="store_true",
                    help="Upload final video to YouTube as public (listed on channel)")
    ap.add_argument("--youtube-unlisted", action="store_true",
                    help="Upload final video to YouTube as unlisted (link-only)")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    if args.date:
        d = datetime.strptime(args.date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    else:
        d = datetime.now(timezone.utc)
    yyyy, mm, dd = d.strftime("%Y"), d.strftime("%m"), d.strftime("%d")
    date_iso = d.strftime("%Y-%m-%d")   # canonical local-fs key
    date_str = f"{yyyy}{mm}{dd}"        # S3 keys + MP4 filenames (legacy compact form)

    frames_date_dir = FRAMES_ROOT / date_iso
    if not frames_date_dir.is_dir():
        log.error(f"No frames dir: {frames_date_dir}")
        return 1

    hours = day_hours(frames_date_dir)
    if not hours:
        log.error(f"No day-dominant hours found for {date_iso}")
        return 1
    log.info(f"Day hours for {date_iso}: {' '.join(hours)}")

    out_date_dir = rerender_dir(date_iso)

    # Download the hourly MP4s the live encoder uploaded.
    s3_video_dir = f"{S3_VIDEOS_PREFIX}{yyyy}/{mm}/{dd}/"
    local_hours = []
    for h in hours:
        name = f"{CAMERA_NAME}_{date_str}_{h}.mp4"
        local = out_date_dir / name
        if not local.exists():
            log.info(f"  downloading {name}…")
            if not s3_download(s3_video_dir + name, local):
                log.error(f"  skipping {name}")
                continue
        local_hours.append(local)

    if not local_hours:
        log.error("Nothing to concat")
        return 1

    # Stream-copy concat
    day_mp4 = out_date_dir / f"{CAMERA_NAME}_{date_str}_rerender.mp4"
    day_mp4.unlink(missing_ok=True)
    log.info(f"Concatenating {len(local_hours)} day hours → {day_mp4.name}")
    if not concat_videos(local_hours, day_mp4):
        return 1

    # Add music
    day_music_mp4 = out_date_dir / f"{CAMERA_NAME}_{date_str}_rerender_music.mp4"
    chosen_mp3 = None
    if args.add_music:
        import select_music as sm
        chosen_mp3 = sm.pick()
        if chosen_mp3 is None:
            return 1
        if not add_music_to_video(day_mp4, MUSIC_PATH, day_music_mp4):
            return 1
        log.info(f"  created: {day_music_mp4.name}")
        MUSIC_PATH.unlink(missing_ok=True)

    upload_target = day_music_mp4 if day_music_mp4.exists() else day_mp4

    # S3 upload (rerender prefix — separate from per-hour videos prefix)
    if args.upload or args.dry_run_upload:
        s3_dir = f"{S3_RERENDER_PREFIX}{yyyy}/{mm}/{dd}/"
        s3_upload(upload_target, s3_dir + upload_target.name, args.dry_run_upload)

    if chosen_mp3 and day_music_mp4.exists():
        import select_music as sm
        sm.log_usage(chosen_mp3, day_music_mp4.name, f"{yyyy}-{mm}-{dd}")
        log.info(f"  logged music use: {chosen_mp3.name}")

    # YouTube upload
    if (args.youtube or args.youtube_unlisted) and upload_target.exists():
        yt_title = d.strftime(YT_TITLE_FMT)
        desc     = f"Daytime sky timelapse, {LOCATION_NAME}."
        # youtube_upload.py lives in the sibling youtube/ package.
        script   = Path(__file__).resolve().parent.parent / "youtube" / "youtube_upload.py"
        cmd = ["python3", str(script), str(upload_target),
               "--title", yt_title, "--description", desc]
        if not args.youtube_unlisted:
            cmd.append("--public")
        log.info(f"Uploading to YouTube: {yt_title}")
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0:
            output = (res.stderr or "") + (res.stdout or "")
            lines = [l for l in output.strip().splitlines() if l.strip()]
            url_line = next((l for l in reversed(lines) if "http" in l), "")
            if url_line:
                log.info(url_line)
            else:
                log.info("YouTube upload returned 0 but no URL line found")
        else:
            log.error(f"YouTube upload failed: {res.stderr[-300:]}")

    log.info("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
