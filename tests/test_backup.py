import io
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet

import backup


class FakePaginator:
    def __init__(self, client):
        self.client = client

    def paginate(self, **kwargs):
        yield {"Contents": [
            {"Key": key, "LastModified": value["modified"]}
            for key, value in self.client.objects.items()
        ]}


class FakeS3:
    def __init__(self):
        self.objects = {}

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return FakePaginator(self)

    def put_object(self, Bucket, Key, Body, **kwargs):
        self.objects[Key] = {
            "body": bytes(Body),
            "modified": datetime.now(timezone.utc),
            "metadata": kwargs.get("Metadata", {}),
        }

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key]["body"])}

    def head_object(self, Bucket, Key):
        return {"Metadata": self.objects[Key]["metadata"]}

    def generate_presigned_url(self, *args, **kwargs):
        return "https://example.invalid/presigned"


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.key = Fernet.generate_key().decode("ascii")
        self.client = FakeS3()
        self.env = patch.dict(os.environ, {
            "BACKUP_S3_BUCKET": "private-test",
            "BACKUP_S3_REGION": "auto",
            "BACKUP_S3_ACCESS_KEY_ID": "test-access",
            "BACKUP_S3_SECRET_ACCESS_KEY": "test-secret",
            "BACKUP_ENCRYPTION_KEY": self.key,
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client_patch = patch.object(backup.boto3, "client", return_value=self.client)
        self.client_patch.start()
        self.addCleanup(self.client_patch.stop)

    def make_db(self, path, value):
        con = sqlite3.connect(path)
        try:
            con.execute("CREATE TABLE sample(value TEXT)")
            con.execute("INSERT INTO sample(value) VALUES(?)", (value,))
            con.commit()
        finally:
            con.close()

    def test_create_and_upload_encrypts_valid_sqlite_snapshot(self):
        source = Path(self.temp.name) / "source.sqlite3"
        self.make_db(source, "hello")
        result = backup.create_and_upload(str(source))
        self.assertIn(result["key"], self.client.objects)
        encrypted = self.client.objects[result["key"]]["body"]
        raw = Fernet(self.key.encode()).decrypt(encrypted)
        check = Path(self.temp.name) / "snapshot-check.sqlite3"
        check.write_bytes(raw)
        con = sqlite3.connect(check)
        try:
            self.assertEqual(con.execute("SELECT value FROM sample").fetchone()[0], "hello")
            self.assertEqual(con.execute("PRAGMA quick_check").fetchone()[0], "ok")
        finally:
            con.close()

    def test_restore_skips_corrupt_latest_and_uses_previous_valid_backup(self):
        old_path = Path(self.temp.name) / "old.sqlite3"
        self.make_db(old_path, "older-good")
        old_result = backup.create_and_upload(str(old_path))
        old_key = old_result["key"]
        old_item = self.client.objects[old_key]
        old_item["modified"] = datetime.now(timezone.utc) - timedelta(minutes=5)

        self.client.objects["timebook/backup/newer-corrupt.sqlite3.fernet"] = {
            "body": b"not-a-fernet-token",
            "modified": datetime.now(timezone.utc),
            "metadata": {},
        }
        destination = Path(self.temp.name) / "restored.sqlite3"
        self.assertTrue(backup.restore_latest(str(destination)))
        con = sqlite3.connect(destination)
        try:
            self.assertEqual(con.execute("SELECT value FROM sample").fetchone()[0], "older-good")
        finally:
            con.close()

    def test_restore_does_not_overwrite_newer_local_database(self):
        source = Path(self.temp.name) / "source.sqlite3"
        self.make_db(source, "remote")
        backup.create_and_upload(str(source))
        destination = Path(self.temp.name) / "local.sqlite3"
        self.make_db(destination, "local-newer")
        future = datetime.now().timestamp() + 120
        os.utime(destination, (future, future))
        self.assertFalse(backup.restore_latest(str(destination)))
        con = sqlite3.connect(destination)
        try:
            self.assertEqual(con.execute("SELECT value FROM sample").fetchone()[0], "local-newer")
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
