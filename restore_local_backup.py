"""Decrypt and verify an encrypted Time Book backup on this computer."""
from __future__ import annotations
import argparse
import os
import sqlite3
import tempfile
from pathlib import Path
from cryptography.fernet import Fernet

parser = argparse.ArgumentParser(description='Restore an encrypted Time Book SQLite backup')
parser.add_argument('backup', nargs='?', default='TimeBookBackups/latest.sqlite3.fernet')
parser.add_argument('--output', default='timebook-restored.sqlite3')
args = parser.parse_args()
key = os.getenv('BACKUP_ENCRYPTION_KEY', '')
if not key:
    raise SystemExit('Set BACKUP_ENCRYPTION_KEY in your environment before restoring.')
raw = Fernet(key.encode('ascii')).decrypt(Path(args.backup).read_bytes())
out = Path(args.output).expanduser().resolve()
out.parent.mkdir(parents=True, exist_ok=True)
fd, tmp = tempfile.mkstemp(prefix='.restore-', dir=str(out.parent))
os.close(fd)
try:
    Path(tmp).write_bytes(raw)
    con = sqlite3.connect(tmp)
    try:
        result = con.execute('PRAGMA quick_check').fetchone()
        if not result or result[0] != 'ok':
            raise RuntimeError(f'Backup integrity check failed: {result!r}')
    finally:
        con.close()
    os.replace(tmp, out)
finally:
    if os.path.exists(tmp):
        os.unlink(tmp)
print(f'Restored verified database to: {out}')
