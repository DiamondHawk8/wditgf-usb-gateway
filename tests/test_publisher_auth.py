from datetime import datetime, timedelta, timezone
import io
import json
import ssl
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from heading_contract import topics
from publisher_auth import (
    AccountApi, AccountError, AccountServiceUnavailable, AccountSession, Expiration, NoRedirects,
)


DEVICE = 'authorized-tracker'
TOKEN = 'T' * 43
USERNAME = 'test-lease-user'
PASSWORD = 'test-lease-password'


def expires_in(seconds):
    instant = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return instant.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def reply(body):
    response = io.BytesIO(json.dumps(body).encode('utf-8'))
    response.status = 200
    return response


def grant(**updates):
    return {
        'deviceId': DEVICE,
        'url': 'mqtts://broker.example.test:8883',
        'topics': list(topics(DEVICE)),
        'clientId': 'test-client-1',
        'username': USERNAME,
        'password': PASSWORD,
        'expiresAt': expires_in(300),
        **updates,
    }


class PublisherApiTests(unittest.TestCase):
    def setUp(self):
        self.api = AccountApi('https://accounts.example.test/api/')
        self.api.opener.open = Mock()
        self.session = AccountSession(TOKEN, Expiration(time.time() + 1000, time.monotonic() + 1000))

    def test_login_and_issuance_send_credentials_only_to_the_https_api(self):
        self.api.opener.open.side_effect = [
            reply({'accessToken': TOKEN, 'expiresAt': expires_in(3600)}),
            reply(grant()),
        ]
        account = self.api.sign_in('owner', 'disposable-login-password')
        credential = self.api.publisher_session(account, DEVICE)
        login_request, lease_request = [call.args[0] for call in self.api.opener.open.call_args_list]
        self.assertEqual(login_request.full_url, 'https://accounts.example.test/api/v1/auth/login')
        self.assertEqual(login_request.get_method(), 'POST')
        self.assertIsNone(login_request.get_header('Authorization'))
        self.assertEqual(json.loads(login_request.data), {'login': 'owner', 'password': 'disposable-login-password'})
        self.assertEqual(lease_request.full_url, f'https://accounts.example.test/api/v1/devices/{DEVICE}/publisher-session')
        self.assertEqual(lease_request.get_method(), 'POST')
        self.assertEqual(lease_request.get_header('Authorization'), 'Bearer ' + TOKEN)
        self.assertEqual(lease_request.data, b'{}')
        self.assertEqual((credential.host, credential.port, credential.client_id, credential.username, credential.password),
                         ('broker.example.test', 8883, 'test-client-1', USERNAME, PASSWORD))
        self.assertEqual(credential.renew_before, 30)
        self.assertNotIn(TOKEN, repr(account))
        self.assertNotIn(credential.client_id, repr(credential))
        self.assertNotIn(USERNAME, repr(credential))
        self.assertNotIn(PASSWORD, repr(credential))

    def test_invalid_leases_are_refused_before_connecting(self):
        for updates in (
                {'deviceId': 'another-device'}, {'topics': ['heading/v1/#', topics(DEVICE)[1]]},
                {'topics': [topics(DEVICE)[0]] * 2}, {'url': 'wss://broker.example.test/mqtt'},
                {'url': 'mqtts://unsafe:secret@broker.example.test'},
                {'url': 'mqtts://broker.example.test/?key=secret'},
                {'url': 'mqtts://broker.example.test/mqtt'}, {'url': 'mqtts://broker.example.test:0'},
                {'expiresAt': expires_in(-1)}, {'expiresAt': expires_in(910)},
                {'expiresAt': '2027-01-01T00:00:00'}, {'clientId': ''}, {'password': None},
        ):
            with self.subTest(updates=updates.keys()):
                self.api.opener.open.return_value = reply(grant(**updates))
                with self.assertRaises(AccountError):
                    self.api.publisher_session(self.session, DEVICE)

    def test_leases_are_bounded_by_the_account_session(self):
        short_session = AccountSession(TOKEN, Expiration(time.time() + 20, time.monotonic() + 20))
        self.api.opener.open.return_value = reply(grant(expiresAt=expires_in(25)))
        with self.assertRaisesRegex(AccountError, 'allowed lifetime'):
            self.api.publisher_session(short_session, DEVICE)

    def test_ownership_denial_and_expired_tokens_have_distinct_safe_errors(self):
        for status, message in ((403, 'device ownership'), (401, 'sign in again')):
            with self.subTest(status=status):
                self.api.opener.open.side_effect = HTTPError(
                    'https://accounts.example.test/', status, PASSWORD, {}, io.BytesIO(TOKEN.encode()),
                )
                with self.assertRaisesRegex(AccountError, message) as failure:
                    self.api.publisher_session(self.session, DEVICE)
                self.assertNotIn(PASSWORD, str(failure.exception))
                self.assertNotIn(TOKEN, str(failure.exception))

    def test_timeout_and_tls_failures_are_distinguished(self):
        self.api.opener.open.side_effect = URLError(TimeoutError(PASSWORD))
        with self.assertRaises(AccountServiceUnavailable):
            self.api.publisher_session(self.session, DEVICE)
        self.api.opener.open.side_effect = URLError(ssl.SSLCertVerificationError(PASSWORD))
        with self.assertRaisesRegex(AccountError, 'certificate hostname') as failure:
            self.api.publisher_session(self.session, DEVICE)
        self.assertNotIsInstance(failure.exception, AccountServiceUnavailable)
        self.assertNotIn(PASSWORD, str(failure.exception))

    def test_expired_session_is_rejected_without_using_the_token(self):
        expired = AccountSession(TOKEN, Expiration(time.time() + 60, time.monotonic() - 1))
        with self.assertRaisesRegex(AccountError, 'account session expired'):
            self.api.publisher_session(expired, DEVICE)
        self.api.opener.open.assert_not_called()

    def test_url_requires_https_and_redirects_are_not_followed(self):
        for url in ('http://accounts.example.test', 'https://user:secret@accounts.example.test'):
            with self.assertRaises(AccountError):
                AccountApi(url)
        handlers = self.api.opener.handlers
        policy = next(handler for handler in handlers if isinstance(handler, NoRedirects))
        self.assertIsNone(policy.redirect_request(None, None, 307, '', {}, 'https://elsewhere.example.test/'))

    def test_lease_remaining_time_cannot_be_extended_by_a_wall_clock_rollback(self):
        expiry = Expiration(1000, 65)
        with patch('publisher_auth.time.time', return_value=800), patch('publisher_auth.time.monotonic', return_value=66):
            self.assertLessEqual(expiry.remaining(), 0)


if __name__ == '__main__':
    unittest.main()
