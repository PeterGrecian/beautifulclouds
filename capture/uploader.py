#!/usr/bin/env python3
"""
uploader — drain captured frames from the tmpfs buffer to the frames dir.

Runs on the capture host alongside skycam_daemon. The daemon writes frames
fast into a small tmpfs buffer; this uploader copies completed frames out to
SKYCAM_DEST_DIR (typically an NFS mount of the processing host's
~/skycam-frames, or a local dir if you process on the same box) and removes
them from the buffer. Keeping the hot capture path on tmpfs and the slow
network/disk write in a separate process stops capture cadence from being
held hostage to upload latency.

Buffer layout (per stream):
  $SKYCAM_BUFFER_DIR/<stream>/<filename>
where <stream> is e.g. "day" (JPEGs), set by the producing daemon. Each
stream's filename starts with epoch_ms.

Destination layout (date-bucketed on the receiver side):
  <DEST_DIR>/YYYY-MM-DD/HH/<filename>   for high-cadence streams
  <DEST_DIR>/YYYY-MM-DD/<filename>      otherwise
HH-bucketing only makes sense for high-cadence streams. The buffer-internal
<stream> subdir is NOT preserved in the destination tree — filenames are
disjoint per stream (_day.jpg, _night.jpg, .npz, .dng) so they coexist.

Rules per stream:
  - Upload (and remove from buffer) any file that is EITHER not the newest
    OR more than 10 seconds old.
  - The "not the newest" rule covers streaming: the daemon may still be
    writing the most recent file, so we never touch it. Everything else
    is safely complete.

Buffer-fill alert:
  - Once per ALERT_COOLDOWN_S, if the tmpfs containing the buffer is
    >= ALERT_THRESHOLD of capacity, run the command in $SKYCAM_ALERT_CMD
    (if set) so you can wire in your own alerting. If unset, the warning is
    just logged.
"""
from __future__ import annotations

import argparse
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

BUFFER_DIR = Path(os.environ.get("SKYCAM_BUFFER_DIR", "/var/lib/skycam-buffer"))
DEST_DIR = Path(os.environ.get("SKYCAM_DEST_DIR",
                               str(Path.home() / "skycam-frames")))
LOOP_INTERVAL_S = 3
MAX_AGE_S = 10
HOUR_BUCKETED_STREAMS = {"day"}

# Optional: a command to run when the buffer is filling up. Receives the
# alert title as its final argument. Leave unset to just log the warning.
ALERT_CMD = os.environ.get("SKYCAM_ALERT_CMD", "")
ALERT_THRESHOLD = 0.80
ALERT_COOLDOWN_S = 3600


def setup_logging(verbose: bool) -> logging.Logger:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    return logging.getLogger("uploader")


def list_stream_files(stream_dir: Path) -> list[tuple[Path, float]]:
    out: list[tuple[Path, float]] = []
    for p in stream_dir.iterdir():
        if not p.is_file():
            continue
        if p.name.endswith(".partial"):
            continue
        try:
            out.append((p, p.stat().st_mtime))
        except FileNotFoundError:
            pass
    out.sort(key=lambda x: x[1])
    return out


def dest_path_for(stream: str, src: Path) -> Path | None:
    """Map a buffer file to its date-bucketed NFS location.

    The buffer-internal <stream> subdir (day/night/etc.) is *not* preserved
    on the destination side — filenames are disjoint per stream (suffixes:
    _day.jpg, _night.jpg, .npz, .dng) so they coexist in one date dir.
    The stream parameter is kept only to drive HH-bucketing for high-cadence
    streams.

    Filename must start with epoch_ms (digits up to the first underscore).
    """
    head = src.name.split("_", 1)[0]
    try:
        epoch_ms = int(head)
    except ValueError:
        return None
    t = time.gmtime(epoch_ms / 1000)
    date = time.strftime("%Y-%m-%d", t)
    if stream in HOUR_BUCKETED_STREAMS:
        return DEST_DIR / date / time.strftime("%H", t) / src.name
    return DEST_DIR / date / src.name


def upload_one(stream: str, src: Path, log: logging.Logger) -> bool:
    dst = dest_path_for(stream, src)
    if dst is None:
        log.error(f"{stream}: unparseable filename {src.name}; skipping")
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".partial")
    try:
        shutil.copy2(str(src), str(tmp))
        os.rename(str(tmp), str(dst))
    except Exception as e:
        log.warning(f"{stream}: upload {src.name} failed: {e}")
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False
    try:
        src.unlink()
    except Exception as e:
        log.warning(f"{stream}: failed to remove source {src}: {e}")
    return True


def sweep_stream(stream: str, stream_dir: Path, log: logging.Logger) -> tuple[int, int]:
    files = list_stream_files(stream_dir)
    if not files:
        return 0, 0
    now = time.time()
    sent = failed = 0
    last_idx = len(files) - 1
    for i, (path, mtime) in enumerate(files):
        is_newest = i == last_idx
        old_enough = (now - mtime) > MAX_AGE_S
        if is_newest and not old_enough:
            continue
        if upload_one(stream, path, log):
            sent += 1
        else:
            failed += 1
    return sent, failed


def sweep_all(log: logging.Logger) -> tuple[int, int]:
    total_sent = total_failed = 0
    for stream_dir in sorted(BUFFER_DIR.iterdir()):
        if not stream_dir.is_dir():
            continue
        sent, failed = sweep_stream(stream_dir.name, stream_dir, log)
        total_sent += sent
        total_failed += failed
    return total_sent, total_failed


def buffer_fill_ratio() -> float:
    st = os.statvfs(BUFFER_DIR)
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    if total == 0:
        return 0.0
    return 1.0 - (free / total)


def send_alert(title: str, detail: str, log: logging.Logger) -> None:
    """Run $SKYCAM_ALERT_CMD with the alert title, if one is configured.

    The warning is always logged; the external command is best-effort so a
    broken alerting hook never takes down capture."""
    log.warning(f"ALERT: {title} — {detail}")
    if not ALERT_CMD:
        return
    try:
        result = subprocess.run(
            [ALERT_CMD, title],
            capture_output=True, text=True, timeout=15,
        )
        if result.returncode != 0:
            log.error(f"alert command rc={result.returncode}: {result.stderr.strip()}")
    except Exception as e:
        log.error(f"alert command failed: {e}")


def run(verbose: bool) -> int:
    log = setup_logging(verbose)
    if not BUFFER_DIR.is_dir():
        log.error(f"buffer dir missing: {BUFFER_DIR}")
        return 1
    DEST_DIR.mkdir(parents=True, exist_ok=True)

    running = True
    def stop(_s, _f):
        nonlocal running
        running = False
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    log.info(
        f"uploader up: {BUFFER_DIR}/<stream> -> {DEST_DIR}/<stream> "
        f"loop={LOOP_INTERVAL_S}s alert>={int(ALERT_THRESHOLD*100)}%"
    )
    last_alert_ts = 0.0
    sweeps = 0
    while running:
        try:
            sent, failed = sweep_all(log)
            sweeps += 1
            if sent or failed:
                log.info(f"sweep {sweeps}: sent={sent} failed={failed}")

            fill = buffer_fill_ratio()
            now = time.time()
            if fill >= ALERT_THRESHOLD and (now - last_alert_ts) > ALERT_COOLDOWN_S:
                send_alert(
                    f"skycam buffer {int(fill*100)}% full",
                    f"tmpfs at {BUFFER_DIR} is {fill*100:.1f}% used; "
                    f"uploader may be falling behind or the destination is unreachable.",
                    log,
                )
                last_alert_ts = now
        except Exception as e:
            log.exception(f"sweep failed: {e}")
        slept = 0.0
        while running and slept < LOOP_INTERVAL_S:
            time.sleep(0.25)
            slept += 0.25

    log.info("shutting down; final flush")
    flushed = 0
    total = 0
    for stream_dir in sorted(BUFFER_DIR.iterdir()):
        if not stream_dir.is_dir():
            continue
        files = list_stream_files(stream_dir)
        total += len(files)
        for path, _ in files:
            if upload_one(stream_dir.name, path, log):
                flushed += 1
    log.info(f"final flush: sent={flushed} of {total}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    return run(args.verbose)


if __name__ == "__main__":
    sys.exit(main())
