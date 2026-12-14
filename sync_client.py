"""Pull a read-only Time Book snapshot and attachments to this PC.

Set TIMEBOOK_SYNC_URL and TIMEBOOK_SYNC_TOKEN in the environment, then run:
    python sync_client.py
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

BASE_URL = os.getenv("TIMEBOOK_SYNC_URL", "").rstrip("/")
TOKEN = os.getenv("TIMEBOOK_SYNC_TOKEN", "")
SYNC_DIR = Path(os.getenv("TIMEBOOK_SYNC_DIR", "timebook_sync"))
INTERVAL = max(60, int(os.getenv("TIMEBOOK_SYNC_INTERVAL", "300")))


def request(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}"})
    with urllib.request.urlopen(req, timeout=60) as response:
        return response.read()


def sync_once() -> None:
    SYNC_DIR.mkdir(parents=True, exist_ok=True)
    data = json.loads(request(f"{BASE_URL}/api/sync/export"))
    temp = SYNC_DIR / "snapshot.json.tmp"
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(SYNC_DIR / "snapshot.json")

    files_dir = SYNC_DIR / "attachments"
    files_dir.mkdir(exist_ok=True)
    for item in data.get("files", []):
        file_id = int(item["id"])
        name = Path(item["filename"]).name
        destination = files_dir / f"{file_id}_{name}"
        if destination.exists():
            continue
        payload = request(f"{BASE_URL}/api/sync/files/{file_id}")
        destination.write_bytes(payload)
    print(f"Sync complete: {len(data.get('requests', []))} requests, {len(data.get('files', []))} files")


def main() -> None:
    if not BASE_URL.startswith("https://") or not TOKEN:
        raise SystemExit("Set TIMEBOOK_SYNC_URL (https://...) and TIMEBOOK_SYNC_TOKEN first.")
    while True:
        try:
            sync_once()
        except (OSError, ValueError, urllib.error.URLError) as exc:
            print(f"Sync failed: {exc}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
