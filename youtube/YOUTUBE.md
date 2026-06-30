# YouTube upload + music

## Automated flow (nightly)

At dusk — detected from the per-frame day/night labels, not the wall clock —
`processor.py` fires `rerender_day.py`, which:

1. Selects the day's pure-day hours (hours with `_day` frames and no `_night`
   frames, so the video doesn't open or close on noisy twilight frames).
2. Downloads those hourly MP4s from S3 and stream-copies them into one
   full-day video (no re-encode — the processor already did the heavy work).
3. Picks a random unused track from `$MUSIC_DIR` and mixes it at 15% volume.
4. Uploads the result to S3 under `$S3_RERENDER_PREFIX`.
5. Uploads to YouTube (public by default) and logs the URL.

## One-time setup

1. In Google Cloud Console, create an OAuth client (Desktop app) for the
   **YouTube Data API v3** and download `client_secret.json`.
2. On a machine with a browser:

   ```bash
   python3 youtube_auth.py --client-secrets /path/to/client_secret.json
   ```

   This saves a token to `~/.config/beautifulclouds/youtube_token.json`
   (override with `$YOUTUBE_TOKEN_PATH`).
3. Copy that token to the processing host at the same path for unattended
   uploads. The token auto-refreshes; re-run `youtube_auth.py` if it ever
   stops working.

## Manual run (backfill or retry)

```bash
python3 ../processing/rerender_day.py --date 2026-05-10 --add-music --upload --youtube
```

Use `--youtube-unlisted` for a link-only upload that won't appear on the
channel or in feeds.

## Video text

Set these (env or `.env`) to control the title and description:

- `LOCATION_NAME` — e.g. `"my back garden"`; appears in the description.
- `YT_TITLE_FMT` — a `strftime` format, e.g. `"Sky timelapse — %-d %b %Y"`.
- `YOUTUBE_TAGS` — comma-separated tags.
- `YOUTUBE_LINKS_FOOTER` — optional footer appended to every description
  (use `\n` for newlines), e.g. links back to your own site.

## Music

Drop royalty-free `*.mp3` tracks (e.g. from the
[YouTube Audio Library](https://studio.youtube.com/audio-library)) into
`$MUSIC_DIR` (default `~/Downloads`). `select_music.py` avoids repeating a
track until all have been used, then cycles. Usage is logged to
`musicarchive/music_log.md`; the mp3s themselves are git-ignored.

## YouTube quota

Each upload costs 1600 units of the default 10,000/day quota (~6 uploads/day).
Quota resets at midnight Pacific. Check it in the Google Cloud Console under
APIs & Services → YouTube Data API v3 → Quotas.
