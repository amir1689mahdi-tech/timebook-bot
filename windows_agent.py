"""Windows companion: randomized Render health requests + automatic backup sync.

Runs only while this Windows computer is powered on and connected to the internet.
"""
from __future__ import annotations

import os
import random
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

try:
    from dotenv import load_dotenv
    load_dotenv('.env.sync')
except Exception:
    pass

SERVER = os.getenv('TIMEBOOK_SERVER_URL', '').rstrip('/')
PING_MIN = max(60, int(os.getenv('TIMEBOOK_PING_MIN_SECONDS', '300')))
PING_MAX = max(PING_MIN, int(os.getenv('TIMEBOOK_PING_MAX_SECONDS', '600')))
SYNC_EVERY = max(120, int(os.getenv('TIMEBOOK_SYNC_INTERVAL_SECONDS', '900')))


def ping_server() -> bool:
    if not SERVER:
        print('TIMEBOOK_SERVER_URL is missing in .env.sync', flush=True)
        return False
    # A short random marker is sent with every request; /healthz remains read-only.
    marker = ''.join(random.choices('abcdefghjkmnpqrstuvwxyz23456789', k=5))
    url = f'{SERVER}/healthz?m={marker}'
    req = urllib.request.Request(
        url,
        headers={'User-Agent': 'TimeBook-Windows-Agent/1.0', 'X-TimeBook-Ping': marker},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            ok = 200 <= response.status < 300
            print(f"[{datetime.now().isoformat(timespec='seconds')}] ping {marker}: HTTP {response.status}", flush=True)
            return ok
    except Exception as exc:
        print(f"[{datetime.now().isoformat(timespec='seconds')}] ping failed: {exc}", flush=True)
        return False


def main() -> None:
    if PING_MAX < PING_MIN:
        raise SystemExit('TIMEBOOK_PING_MAX_SECONDS must be >= TIMEBOOK_PING_MIN_SECONDS')
    print('TimeBook Windows agent started. Ctrl+C to stop.', flush=True)
    print(f'Random ping interval: {PING_MIN}-{PING_MAX} seconds; backup sync interval: {SYNC_EVERY} seconds.', flush=True)
    next_sync = 0.0
    while True:
        now = time.monotonic()
        if now >= next_sync:
            try:
                from sync_client import sync_once
                result = sync_once()
                print(f'[{datetime.now().isoformat(timespec="seconds")}] backup sync exit code: {result}', flush=True)
            except Exception as exc:
                print(f'Backup sync error: {exc}', flush=True)
            next_sync = time.monotonic() + SYNC_EVERY
        ping_server()
        delay = random.randint(PING_MIN, PING_MAX)
        print(f'Next health request in {delay // 60}m {delay % 60}s.', flush=True)
        time.sleep(delay)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('TimeBook Windows agent stopped.', flush=True)
