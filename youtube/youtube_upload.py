#!/usr/bin/env python3
"""
Upload a single video to YouTube (test/manual use).

Usage:
    python3 youtube_upload.py s3://your-bucket/skycam/videos/2026/05/07/sky_20260507_09.mp4
    python3 youtube_upload.py /path/to/local/video.mp4

The video is uploaded as unlisted by default. Use --public to make it public.
Token must already exist at ~/.config/beautifulclouds/youtube_token.json
(run youtube_auth.py first).
"""

import argparse
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

import boto3
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

TOKEN_PATH = Path(os.environ.get(
    "YOUTUBE_TOKEN_PATH",
    str(Path.home() / ".config" / "beautifulclouds" / "youtube_token.json")))
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

# Appended to every video description, if set, so the channel points back at
# your own hub/links. Configure via $YOUTUBE_LINKS_FOOTER (use \n for
# newlines). Empty by default — no personal links baked into the public repo.
LINKS_FOOTER = os.environ.get("YOUTUBE_LINKS_FOOTER", "").replace("\\n", "\n")
# Comma-separated YouTube tags.
YOUTUBE_TAGS = [t.strip() for t in os.environ.get(
    "YOUTUBE_TAGS", "timelapse,sky,clouds").split(",") if t.strip()]
# Default privacy text used in the description footer location.
LOCATION_NAME = os.environ.get("LOCATION_NAME", "the sky")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)


def load_credentials() -> Credentials:
    if not TOKEN_PATH.exists():
        sys.exit(f"Token not found at {TOKEN_PATH}. Run youtube_auth.py first.")
    creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    if creds.expired or not creds.valid:
        log.info("Refreshing access token...")
        creds.refresh(Request())
        TOKEN_PATH.write_text(creds.to_json())
    return creds


def download_from_s3(s3_uri: str, dest: Path) -> None:
    # s3://bucket/key
    parts = s3_uri[5:].split("/", 1)
    bucket, key = parts[0], parts[1]
    log.info(f"Downloading s3://{bucket}/{key} → {dest}")
    s3 = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "eu-west-1"))
    s3.download_file(bucket, key, str(dest))


def upload_video(video_path: Path, title: str, description: str, privacy: str) -> str:
    creds = load_credentials()
    youtube = build("youtube", "v3", credentials=creds)

    if LINKS_FOOTER.strip() and LINKS_FOOTER.strip() not in description:
        description = description + LINKS_FOOTER

    body = {
        "snippet": {
            "title": title,
            "description": description,
            "categoryId": "22",  # People & Blogs
            "tags": YOUTUBE_TAGS,
        },
        "status": {
            "privacyStatus": privacy,
        },
    }

    media = MediaFileUpload(str(video_path), mimetype="video/mp4", resumable=True, chunksize=4 * 1024 * 1024)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    log.info(f"Uploading {video_path.name} ({video_path.stat().st_size / 1e6:.1f} MB) as {privacy}...")
    response = None
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                log.info(f"  {int(status.progress() * 100)}%")
        except HttpError as e:
            if e.resp.status in (500, 502, 503, 504):
                log.warning(f"Server error {e.resp.status}, retrying in 5s...")
                time.sleep(5)
            else:
                raise
        except (TimeoutError, OSError) as e:
            log.warning(f"Network error ({e}), retrying in 10s...")
            time.sleep(10)

    video_id = response["id"]
    log.info(f"Done — https://www.youtube.com/watch?v={video_id}")
    return video_id


def main():
    parser = argparse.ArgumentParser(description="Upload a video to YouTube")
    parser.add_argument("video", help="Local path or s3:// URI to the MP4")
    parser.add_argument("--title", help="Video title (auto-generated from filename if omitted)")
    parser.add_argument("--description", default=f"Sky timelapse, {LOCATION_NAME}.")
    parser.add_argument("--public", action="store_true", help="Make the video public (default: unlisted)")
    args = parser.parse_args()

    privacy = "public" if args.public else "unlisted"

    if args.video.startswith("s3://"):
        with tempfile.TemporaryDirectory() as tmpdir:
            filename = args.video.split("/")[-1]
            local = Path(tmpdir) / filename
            download_from_s3(args.video, local)
            title = args.title or _title_from_filename(filename)
            upload_video(local, title, args.description, privacy)
    else:
        local = Path(args.video)
        if not local.exists():
            sys.exit(f"File not found: {local}")
        title = args.title or _title_from_filename(local.name)
        upload_video(local, title, args.description, privacy)


def _title_from_filename(filename: str) -> str:
    # sky_20260507_09.mp4 → "Sky — 2026-05-07 09:00 UTC"
    stem = Path(filename).stem  # sky_20260507_09
    parts = stem.split("_")
    if len(parts) >= 3:
        date_s = parts[1]  # 20260507
        hour_s = parts[2]  # 09
        date_fmt = f"{date_s[:4]}-{date_s[4:6]}-{date_s[6:8]}"
        return f"Sky — {date_fmt} {hour_s}:00 UTC"
    return stem


if __name__ == "__main__":
    main()
