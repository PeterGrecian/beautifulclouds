# Beautiful Clouds

Public, standalone cloud time-lapse pipeline: a Raspberry Pi captures the sky,
a worker encodes hourly + daily videos and publishes them to AWS S3 and the
Beautiful Clouds YouTube channel. See README.md for the full picture.

## Architecture

Two hosts, split at the JPEG boundary:

- **capture host** (`capture/`) — Pi running `skycam_daemon.py` (2 s cadence,
  picamera2, day/night state machine) + `uploader.py` (tmpfs buffer → frames
  dir). Owns everything up to writing `{epoch_ms}_{day|night}.jpg`.
- **processing host** (`processing/`) — any Linux box with ffmpeg, running
  `processor.py`: watches the frames dir, encodes each completed hour to a
  60 fps MP4 → S3, and at dusk concatenates the day's day-hours → S3 + YouTube
  (`rerender_day.py`). Owns everything downstream of the JPEG.

`youtube/` holds the OAuth setup + upload + music selection, shared by the
processing host.

## Conventions

- **Config is all environment variables.** No secrets in the repo. `S3_BUCKET`
  has no default on purpose (fail loud, not silent). See `.env.example`.
- **Timestamps:** internal keys (filenames, S3 keys, dirs) are UTC; the burnt-in
  `HH:MM` and any human-facing text are Europe/London (`frame_burn.py` uses
  `ZoneInfo`).
- **`paths.py` is the single source of truth** for every dated path. It's
  self-contained — no external/private path library.
- **Retention is the only deleter.** `retention.py` prunes dated dirs older
  than `RETAIN_DAYS` (default 2) once a day is published; nothing else deletes
  capture/processing data. The processor runs it after each day's dusk
  rerender, with a wallclock fallback so a camera that never goes dark still
  gets pruned.

## Frame lifecycle

```
capture → tmpfs buffer → uploader → frames/YYYY-MM-DD/HH/{epoch_ms}_{day|night}.jpg
        → processor (hourly encode) → processed/ + S3
        → dusk: rerender_day → day video → S3 + YouTube
        → retention sweep: drop dirs older than RETAIN_DAYS
```

## Provenance

Extracted (fresh copy, new history) from a larger private monorepo where this
ran as "skycam"/"cloudcam". The historic `skycam`/`sky` directory and filename
prefixes are kept so existing S3 layouts keep working; everything host-specific
was parameterised on the way out.
