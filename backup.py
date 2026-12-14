"""Encrypted, versioned SQLite backups to an S3-compatible object store."""
from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import boto3
from cryptography.fernet import Fernet, InvalidToken

log = logging.getLogger('timebook.backup')


def configured() -> bool:
    required = ('BACKUP_S3_BUCKET', 'BACKUP_S3_ACCESS_KEY_ID',
                'BACKUP_S3_SECRET_ACCESS_KEY', 'BACKUP_ENCRYPTION_KEY')
    return all(os.getenv(name, '').strip() for name in required)


def _client():
    if not configured():
        raise RuntimeError('Encrypted backup storage is not configured.')
    return boto3.client(
        's3',
        endpoint_url=os.getenv('BACKUP_S3_ENDPOINT_URL') or None,
        region_name=os.getenv('BACKUP_S3_REGION', 'auto'),
        aws_access_key_id=os.environ['BACKUP_S3_ACCESS_KEY_ID'],
        aws_secret_access_key=os.environ['BACKUP_S3_SECRET_ACCESS_KEY'],
    )


def _fernet() -> Fernet:
    try:
        return Fernet(os.environ['BACKUP_ENCRYPTION_KEY'].encode('ascii'))
    except Exception as exc:
        raise RuntimeError('BACKUP_ENCRYPTION_KEY must be a valid Fernet key.') from exc


def _bucket() -> str:
    return os.environ['BACKUP_S3_BUCKET'].strip()


def backup_objects() -> list[dict[str, Any]]:
    """Return versioned backup objects newest first."""
    client = _client()
    paginator = client.get_paginator('list_objects_v2')
    items: list[dict[str, Any]] = []
    for page in paginator.paginate(Bucket=_bucket(), Prefix='timebook/backup/'):
        items.extend(page.get('Contents', []))
    return sorted(items, key=lambda item: item['LastModified'], reverse=True)


def latest_object() -> dict[str, Any] | None:
    items = backup_objects()
    return items[0] if items else None


def create_and_upload(database_path: str) -> dict[str, str]:
    """Use SQLite's online backup API, encrypt the snapshot, then upload it."""
    source = Path(database_path)
    source.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='timebook-backup-') as tmp:
        snapshot = Path(tmp) / 'snapshot.sqlite3'
        src = sqlite3.connect(str(source), timeout=30)
        dst = sqlite3.connect(str(snapshot))
        try:
            src.backup(dst)
            result = dst.execute('PRAGMA quick_check').fetchone()
            if not result or result[0] != 'ok':
                raise RuntimeError(f'SQLite backup integrity check failed: {result!r}')
        finally:
            dst.close()
            src.close()
        raw = snapshot.read_bytes()
        encrypted = _fernet().encrypt(raw)
        digest = hashlib.sha256(encrypted).hexdigest()
        stamp = datetime.now(timezone.utc).strftime('%Y/%m/%d/%H%M%S')
        key = f'timebook/backup/{stamp}-{digest[:12]}.sqlite3.fernet'
        _client().put_object(
            Bucket=_bucket(), Key=key, Body=encrypted,
            ContentType='application/octet-stream',
            Metadata={'sha256': digest, 'format': 'sqlite3-fernet-v1'},
        )
        log.info('Encrypted database backup uploaded: %s', key)
        return {'key': key, 'sha256': digest}


def restore_latest(database_path: str) -> bool:
    """Restore the newest decryptable, integrity-checked snapshot.

    If the newest object is damaged, try older versions instead of failing
    immediately. Never overwrite a newer local database.
    """
    if not configured():
        log.warning('Remote backups are not configured; startup cannot restore a remote snapshot.')
        return False

    items = backup_objects()
    if not items:
        log.info('No remote backup exists yet; a first backup will be created at startup.')
        return False

    destination = Path(database_path)
    local_candidates = [destination, Path(str(destination) + '-wal'), Path(str(destination) + '-shm')]
    local_mtime = max(
        (candidate.stat().st_mtime for candidate in local_candidates if candidate.exists()),
        default=0,
    )
    newest_remote_mtime = items[0]['LastModified'].timestamp()
    if local_mtime > newest_remote_mtime:
        log.info('Local database is newer than the latest remote backup; keeping local data.')
        return False

    client = _client()
    selected_raw = None
    selected_key = None
    for item in items:
        try:
            response = client.get_object(Bucket=_bucket(), Key=item['Key'])
            encrypted = response['Body'].read()
            raw = _fernet().decrypt(encrypted)
            with tempfile.NamedTemporaryFile(prefix='timebook-check-', suffix='.sqlite3') as check_file:
                check_file.write(raw)
                check_file.flush()
                check = sqlite3.connect(check_file.name)
                try:
                    result = check.execute('PRAGMA quick_check').fetchone()
                finally:
                    check.close()
            if not result or result[0] != 'ok':
                raise RuntimeError(f'SQLite integrity check failed: {result!r}')
            selected_raw = raw
            selected_key = item['Key']
            break
        except (InvalidToken, sqlite3.DatabaseError, RuntimeError, KeyError, OSError) as exc:
            log.warning('Skipping invalid remote backup %s: %s', item.get('Key', '<unknown>'), exc)

    if selected_raw is None:
        raise RuntimeError('No valid encrypted SQLite backup was found in remote storage.')

    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix='timebook-restore-', suffix='.sqlite3', dir=str(destination.parent)
    )
    os.close(fd)
    try:
        Path(temp_name).write_bytes(selected_raw)
        # A restored main database must not be paired with stale WAL/SHM sidecars.
        for sidecar in (Path(str(destination) + '-wal'), Path(str(destination) + '-shm')):
            if sidecar.exists():
                sidecar.unlink()
        os.replace(temp_name, destination)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)

    log.info('Restored database from remote backup: %s', selected_key)
    return True


def latest_download_info(expiry_seconds: int = 900) -> dict[str, str] | None:
    item = latest_object()
    if not item:
        return None
    url = _client().generate_presigned_url(
        'get_object', Params={'Bucket': _bucket(), 'Key': item['Key']},
        ExpiresIn=expiry_seconds,
    )
    head = _client().head_object(Bucket=_bucket(), Key=item['Key'])
    return {
        'key': item['Key'],
        'last_modified': item['LastModified'].astimezone(timezone.utc).isoformat(),
        'download_url': url,
        'sha256': head.get('Metadata', {}).get('sha256', ''),
    }
