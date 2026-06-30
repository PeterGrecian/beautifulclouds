# Beautiful Clouds

Point a Raspberry Pi camera at the sky, and every day it publishes a full-day
cloud time-lapse — hourly videos and a stitched-together day video — to AWS S3
and the [**Beautiful Clouds** YouTube channel](https://www.youtube.com/channel/UCXbk1ItK5B8RAqhUPNTX7zw).

This is the standalone, public version of the pipeline. It runs in three
parts:

```
 capture host (a Pi)            processing host (any Linux box)
 ┌──────────────┐  frames       ┌──────────────────────────────┐
 │ skycam_daemon│ ───tmpfs───▶  │ processor                    │
 │   uploader   │   buffer      │  hourly encode → S3          │
 └──────────────┘   then        │  dusk: day concat → S3 + ──▶ YouTube
                    NFS/local    │  retention: prune old days   │
                                 └──────────────────────────────┘
```

The boundary between the two is the JPEG: the capture host owns everything up
to writing frames, and the processing host owns everything downstream
(encode, upload, publish, prune).

## Layout

| Dir | What runs there | Key files |
|---|---|---|
| `capture/` | On the Pi | `skycam_daemon.py` (capture), `uploader.py` (buffer → frames dir), `*.service` |
| `processing/` | On the worker | `processor.py` (hourly encode + dusk rerender + retention), `rerender_day.py` (day concat + YouTube), `frame_burn.py`, `retention.py`, `paths.py`, `tree_mask.png` |
| `youtube/` | On the worker | `youtube_auth.py` (one-time OAuth), `youtube_upload.py`, `select_music.py` |
| `config/` | — | example env + notes |

## How it works

**Capture** (`skycam_daemon.py`) takes one frame every 2 s at 1296×729, using
hardware-clocked cadence (picamera2 `FrameDurationLimits`, not `sleep`). A
day/night state machine drives auto vs. manual exposure and tags each frame
`{epoch_ms}_day.jpg` / `{epoch_ms}_night.jpg`. Frames go into a small tmpfs
buffer so the hot path never waits on disk or network.

**Upload** (`uploader.py`) drains completed frames out of the buffer to the
frames directory (an NFS mount of the worker, or a local dir) bucketed by
`YYYY-MM-DD/HH/`.

**Process** (`processor.py`) watches the frames dir and, as each hour
completes, encodes it to a 60 fps MP4 with per-frame work (tree-EMA to freeze
wind-blown foliage, autocontrast, dark-frame substitution, night denoise, and
a PIL `HH:MM` burn-in), then uploads to S3. At dusk — detected from the
per-frame day/night labels, not the clock — it concatenates the day's day-hours
into one video, adds a random backing track, and pushes it to S3 + YouTube via
`rerender_day.py`.

**Retention** (`retention.py`) keeps disk use flat: once the day is encoded
and uploaded, anything older than `RETAIN_DAYS` (default **2**) is deleted from
the frames, processed, and rerender dirs. The finished videos live on S3 and
YouTube, so the local frames only need to survive long enough to be published.
This is the **only** thing that deletes capture/processing data.

## Quick start

### 1. Capture host (Raspberry Pi)

```bash
sudo apt install python3-picamera2 python3-pil
sudo install -d /opt/beautifulclouds && sudo cp -r capture /opt/beautifulclouds/
# create the tmpfs buffer (see config/ for an fstab line), then:
sudo cp capture/skycam-capture.service capture/skycam-uploader.service /etc/systemd/system/
# edit User/paths/SKYCAM_DEST_DIR in the units, then:
sudo systemctl enable --now skycam-capture skycam-uploader
journalctl -u skycam-capture -f
```

### 2. Processing host (any Linux box with ffmpeg)

```bash
sudo apt install ffmpeg
python3 -m venv venv && . venv/bin/activate && pip install -r requirements.txt
cp .env.example .env        # then edit: set S3_BUCKET and the YouTube bits
sudo cp processing/skycam-processor.service /etc/systemd/system/
# set S3_BUCKET (required) and paths in the unit, then:
sudo systemctl enable --now skycam-processor
journalctl -u skycam-processor -f
```

### 3. YouTube (one-time, on a machine with a browser)

```bash
python3 youtube/youtube_auth.py --client-secrets /path/to/client_secret.json
# copy the saved token to the processing host:
#   ~/.config/beautifulclouds/youtube_token.json
```

See [youtube/YOUTUBE.md](youtube/YOUTUBE.md) for the full YouTube + music flow.

## Configuration

Everything is driven by environment variables (see [.env.example](.env.example)).
The ones you must set:

- **`S3_BUCKET`** — your S3 bucket. There is no default, so a misconfigured
  deploy fails loudly instead of writing somewhere unexpected.
- **YouTube** — OAuth token path + `LOCATION_NAME` / `YT_TITLE_FMT` for the
  video text. Leave `YOUTUBE_UPLOAD=0` to run S3-only.

`RETAIN_DAYS` controls the disk window (default 2 days).

## Hardware notes

Built for the OV5647 (Pi Camera v1) but works with any picamera2-supported
sensor — tune the exposure constants at the top of `skycam_daemon.py` for
yours. The `tree_mask.png` is an example foliage mask; repaint it (white = use
the temporal-EMA, black = keep raw) to match your own scene, or set
`TREE_MASK_MODE=auto` for an automatic chroma-key mask.

## A standin camera

The reference deployment captures from a dedicated sky-pointing Pi. If you're
bringing your own hardware, any Pi + camera works — set `SKYCAM_DEST_DIR` to
wherever your processing host reads frames and you're done.

## License

See [LICENSE](LICENSE).
