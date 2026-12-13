import hashlib
import hmac
import json
import unittest
from urllib.parse import urlencode

from auth import validate_init_data


TOKEN = '123456789:TEST_TOKEN_FOR_UNIT_TESTS_ONLY'
NOW = 1_800_000_000
USER = {'id': 987654321, 'first_name': 'Test User', 'username': 'test_user'}


def signed_init_data(fields):
    pairs = dict(fields)
    check = '\n'.join(f'{k}={v}' for k, v in sorted(pairs.items()))
    secret = hmac.new(b'WebAppData', TOKEN.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode([*pairs.items(), ('hash', digest)])


class InitDataValidationTests(unittest.TestCase):
    def test_accepts_signature_field_and_validates_it_as_part_of_hmac(self):
        fields = {
            'auth_date': str(NOW - 30),
            'user': json.dumps(USER, separators=(',', ':')),
            'query_id': 'query-test',
            'signature': 'telegram-ed25519-signature-placeholder',
        }
        raw = signed_init_data(fields)
        user, error = validate_init_data(raw, TOKEN, now=NOW)
        self.assertIsNone(error)
        self.assertEqual(user, USER)

    def test_accepts_legacy_init_data_without_signature(self):
        fields = {
            'auth_date': str(NOW - 30),
            'user': json.dumps(USER, separators=(',', ':')),
            'query_id': 'query-test',
        }
        user, error = validate_init_data(signed_init_data(fields), TOKEN, now=NOW)
        self.assertIsNone(error)
        self.assertEqual(user, USER)

    def test_rejects_tampered_signature_field(self):
        fields = {
            'auth_date': str(NOW - 30),
            'user': json.dumps(USER, separators=(',', ':')),
            'signature': 'original',
        }
        raw = signed_init_data(fields).replace('signature=original', 'signature=changed')
        user, error = validate_init_data(raw, TOKEN, now=NOW)
        self.assertIsNone(user)
        self.assertEqual(error, 'hash_mismatch')

    def test_rejects_expired_init_data(self):
        fields = {'auth_date': str(NOW - 90_000), 'user': json.dumps(USER)}
        user, error = validate_init_data(signed_init_data(fields), TOKEN, now=NOW)
        self.assertIsNone(user)
        self.assertEqual(error, 'auth_date_out_of_range')

    def test_rejects_duplicate_keys(self):
        fields = {'auth_date': str(NOW - 30), 'user': json.dumps(USER)}
        raw = signed_init_data(fields) + '&auth_date=' + str(NOW - 30)
        user, error = validate_init_data(raw, TOKEN, now=NOW)
        self.assertIsNone(user)
        self.assertEqual(error, 'duplicate_keys')


if __name__ == '__main__':
    unittest.main()
