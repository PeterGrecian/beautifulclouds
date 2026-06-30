#!/usr/bin/env python3
"""
One-time OAuth2 setup for YouTube uploads.
Run this on a machine with a browser. Saves the token to
~/.config/beautifulclouds/youtube_token.json. Copy that file to the
processing host for unattended uploads.

Usage:
    python3 youtube_auth.py --client-secrets /path/to/client_secret.json
"""

import argparse
import os
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
TOKEN_PATH = Path(os.environ.get(
    "YOUTUBE_TOKEN_PATH",
    str(Path.home() / ".config" / "beautifulclouds" / "youtube_token.json")))


def main():
    parser = argparse.ArgumentParser(description="YouTube OAuth2 setup")
    parser.add_argument("--client-secrets", required=True, help="Path to client_secret.json from Google Cloud Console")
    parser.add_argument("--token-out", default=str(TOKEN_PATH), help=f"Where to save the token (default: {TOKEN_PATH})")
    args = parser.parse_args()

    out_path = Path(args.token_out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    flow = InstalledAppFlow.from_client_secrets_file(args.client_secrets, SCOPES)
    credentials = flow.run_local_server(port=8080, open_browser=True)

    out_path.write_text(credentials.to_json())
    out_path.chmod(0o600)
    print(f"Token saved to {out_path}")
    print("Copy this file to the processing host at the same path for unattended uploads.")


if __name__ == "__main__":
    main()
