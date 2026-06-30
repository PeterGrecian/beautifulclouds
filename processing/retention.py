"""Time-based retention — keep only the last N days of frames and processed data.

Beautiful Clouds publishes the finished hourly + daily videos to S3 and
YouTube, so the local frames and intermediate MP4s only need to live long
enough to be encoded and uploaded. This module is the *only* thing that
deletes capture/processing data: the processor calls `sweep()` once per day
after that day's work is done.

Policy
------
Keep today, yesterday, and anything within RETAIN_DAYS days of today (UTC).
Delete every dated artefact older than that, across all three roots
(rerender → processed → frames). Two days is the default: it leaves a full
buffer day in case an upload failed and needs a retry, while keeping disk
use flat regardless of how long capture has been running.

Deletion unit is a whole dated directory (YYYY-MM-DD), so a date is freed
atomically and downstream consumers never see a half-deleted day.
"""
from __future__ import annotations

import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from paths import canonical_date_key, retention_roots

# How many days back to keep, counting today as day 0. The default of 2
# keeps today + yesterday + the day before — enough to retry a failed
# upload without letting disk use grow unbounded.
RETAIN_DAYS = int(os.environ.get("RETAIN_DAYS", "2"))


def _cutoff_key(retain_days: int, now: datetime | None = None) -> str:
    """Oldest date key to keep. Anything strictly older is deleted."""
    now = now or datetime.now(timezone.utc)
    return (now - timedelta(days=retain_days)).strftime("%Y-%m-%d")


def _dated_dirs(root: Path) -> list[tuple[str, Path]]:
    """Top-level YYYY-MM-DD directories under root, as (date_key, path)."""
    out: list[tuple[str, Path]] = []
    if not root.is_dir():
        return out
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        key = canonical_date_key(child)
        if key is not None:
            out.append((key, child))
    return out


def sweep(retain_days: int = RETAIN_DAYS, dry_run: bool = False,
          log=None) -> int:
    """Delete dated directories older than `retain_days` across all roots.

    Returns the number of directories deleted (or that would be, under
    dry_run). Pass a logger to record each deletion; otherwise prints.
    """
    def _say(msg: str) -> None:
        (log.info if log is not None else print)(msg)

    cutoff = _cutoff_key(retain_days)
    deleted = 0
    for root in retention_roots():
        for date_key, path in _dated_dirs(root):
            if date_key >= cutoff:
                continue
            if dry_run:
                _say(f"retention: [dry-run] would delete {path} (date {date_key})")
                deleted += 1
                continue
            try:
                shutil.rmtree(path)
                _say(f"retention: deleted {path} (date {date_key}, older than {cutoff})")
                deleted += 1
            except Exception as e:
                _say(f"retention: failed to delete {path}: {e}")
    return deleted


def main() -> int:
    import argparse
    import logging
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--retain-days", type=int, default=RETAIN_DAYS,
                    help=f"Days to keep, today = day 0 (default {RETAIN_DAYS}).")
    ap.add_argument("--dry-run", action="store_true",
                    help="Print what would be deleted; touch nothing.")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    log = logging.getLogger("retention")
    cutoff = _cutoff_key(args.retain_days)
    log.info(f"retention sweep: keeping dates >= {cutoff} "
             f"(retain_days={args.retain_days}, dry_run={args.dry_run})")
    n = sweep(args.retain_days, dry_run=args.dry_run, log=log)
    log.info(f"retention sweep: {n} dated dir(s) "
             f"{'would be ' if args.dry_run else ''}deleted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
