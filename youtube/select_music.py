#!/usr/bin/env python3
"""
Pick a random unused track from ~/Downloads/*.mp3 and copy it to ~/Downloads/music.mp3.

"Used" means it appears in the music log. Tracks cycle back once all have been used.

Usage:
  python3 select_music.py            # pick and stage music.mp3
  python3 select_music.py --dry-run  # print what would be picked, don't copy
"""

import argparse
import os
import random
import shutil
import sys
from pathlib import Path

# Directory holding the candidate *.mp3 tracks. Defaults to ~/Downloads;
# override with $MUSIC_DIR.
DOWNLOADS     = Path(os.environ.get("MUSIC_DIR", str(Path.home() / "Downloads")))
MUSIC_PATH    = DOWNLOADS / "music.mp3"
# Where the usage log lives. Defaults to a repo-local musicarchive/ next to
# this file; override with $MUSIC_LOG_DIR.
ARCHIVE_DIR   = Path(os.environ.get("MUSIC_LOG_DIR",
                                    str(Path(__file__).resolve().parent / "musicarchive")))
MUSIC_LOG     = ARCHIVE_DIR / "music_log.md"


def parse_filename(path: Path) -> tuple[str, str]:
    """Return (track, artist) from 'Track - Artist.mp3' or best-effort."""
    stem = path.stem
    if " - " in stem:
        track, artist = stem.split(" - ", 1)
        return track.strip(), artist.strip()
    return stem, ""


def used_filenames() -> set[str]:
    """Return set of mp3 filenames already recorded in music_log.md."""
    if not MUSIC_LOG.exists():
        return set()
    used = set()
    for line in MUSIC_LOG.read_text().splitlines():
        # Table rows: | date | video | track | artist | filename |
        if line.startswith("|") and not line.startswith("| Date"):
            cols = [c.strip() for c in line.strip("|").split("|")]
            if len(cols) >= 5 and cols[4]:
                used.add(cols[4])
    return used


def available_tracks() -> list[Path]:
    """All mp3s in ~/Downloads except music.mp3 itself."""
    return [p for p in sorted(DOWNLOADS.glob("*.mp3")) if p.name != "music.mp3"]


def pick(dry_run: bool = False) -> Path | None:
    tracks = available_tracks()
    if not tracks:
        print("No mp3s found in ~/Downloads", file=sys.stderr)
        return None

    used = used_filenames()
    unused = [t for t in tracks if t.name not in used]
    pool = unused if unused else tracks  # cycle back when all used

    chosen = random.choice(pool)
    track, artist = parse_filename(chosen)
    cycled = " (all used — cycling)" if not unused else ""
    print(f"Selected: {track} — {artist}{cycled}")

    if not dry_run:
        shutil.copy2(chosen, MUSIC_PATH)
        print(f"Staged:   {MUSIC_PATH}")

    return chosen


def log_usage(mp3_path: Path, video_name: str, date_str: str):
    """Append a row to music_log.md. date_str is YYYY-MM-DD."""
    track, artist = parse_filename(mp3_path)
    row = f"| {date_str} | {video_name} | {track} | {artist} | {mp3_path.name} |"

    lines = MUSIC_LOG.read_text().splitlines() if MUSIC_LOG.exists() else []

    # Find the table and append after the last data row
    out = []
    in_table = False
    inserted = False
    for line in lines:
        out.append(line)
        if line.startswith("| Date"):
            in_table = True
        elif in_table and not line.startswith("|"):
            out.insert(-1, row)
            inserted = True
            in_table = False
    if not inserted:
        out.append(row)

    MUSIC_LOG.parent.mkdir(parents=True, exist_ok=True)
    MUSIC_LOG.write_text("\n".join(out) + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    result = pick(dry_run=args.dry_run)
    sys.exit(0 if result else 1)


if __name__ == "__main__":
    main()
