"""Download the newest encrypted Time Book backup to this computer.

Configure TIMEBOOK_SERVER_URL, TIMEBOOK_SYNC_TOKEN and TIMEBOOK_BACKUP_DIR.
This script is cross-platform and can be run at login/startup or on a schedule.
"""
from __future__ import annotations

import json
import os
import hashlib
import sys
import tempfile
import time
import argparse
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv('.env.sync')
except Exception:
    pass

SERVER = os.getenv('TIMEBOOK_SERVER_URL', '').rstrip('/')
TOKEN = os.getenv('TIMEBOOK_SYNC_TOKEN', '')
BACKUP_DIR = Path(os.getenv('TIMEBOOK_BACKUP_DIR', str(Path.home() / 'TimeBookBackups'))).expanduser()


def request_json(url: str, headers: dict[str, str] | None = None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=60) as response:
        return json.loads(response.read().decode('utf-8'))


def sync_once() -> int:
    if not SERVER or not TOKEN:
        print('Set TIMEBOOK_SERVER_URL and TIMEBOOK_SYNC_TOKEN first.', file=sys.stderr)
        return 2
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    try:
        info = request_json(SERVER + '/sync/latest', {'Authorization': f'Bearer {TOKEN}'})
    except urllib.error.HTTPError as exc:
        print(f'Sync request failed: HTTP {exc.code}', file=sys.stderr)
        return 1
    except Exception as exc:
        print(f'Sync request failed: {exc}', file=sys.stderr)
        return 1
    if not info.get('available'):
        print('No server backup is available yet.')
        return 0
    key = info['key']
    state_file = BACKUP_DIR / '.last-server-backup.json'
    if state_file.exists():
        try:
            if json.loads(state_file.read_text('utf-8')).get('key') == key:
                print('Already up to date.')
                return 0
        except Exception:
            pass
    filename = Path(key).name
    final_path = BACKUP_DIR / filename
    fd, temp_name = tempfile.mkstemp(prefix='.download-', dir=str(BACKUP_DIR))
    os.close(fd)
    try:
        req = urllib.request.Request(info['download_url'])
        with urllib.request.urlopen(req, timeout=180) as response, open(temp_name, 'wb') as out:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
        if os.path.getsize(temp_name) < 100:
            raise RuntimeError('Downloaded backup is unexpectedly small.')
        expected_hash = info.get('sha256', '')
        if expected_hash and hashlib.sha256(Path(temp_name).read_bytes()).hexdigest() != expected_hash:
            raise RuntimeError('Downloaded backup checksum does not match server metadata.')
        os.replace(temp_name, final_path)
        latest = BACKUP_DIR / 'latest.sqlite3.fernet'
        temp_latest = BACKUP_DIR / '.latest.tmp'
        temp_latest.write_bytes(final_path.read_bytes())
        os.replace(temp_latest, latest)
        state_file.write_text(json.dumps({
            'key': key,
            'last_modified': info.get('last_modified'),
            'synced_at': datetime.now(timezone.utc).isoformat(),
        }, ensure_ascii=False, indent=2), encoding='utf-8')
        print(f'Backup synchronized: {final_path}')
        return 0
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Sync encrypted Time Book backups from the server')
    parser.add_argument('--watch', action='store_true', help='keep checking for newer backups')
    parser.add_argument('--interval', type=int, default=900, help='watch interval in seconds (minimum 120)')
    args = parser.parse_args()
    if args.watch:
        while True:
            sync_once()
            time.sleep(max(120, args.interval))
    else:
        raise SystemExit(sync_once())
