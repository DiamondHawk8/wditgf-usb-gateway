"""Short-lived owner credentials from the WDITGF HTTPS account API."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from http.client import HTTPException
import json
import re
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener

from heading_contract import topics


HTTP_TIMEOUT_SECONDS = 7.0
MAX_LEASE_SECONDS = 900.0
MAX_REPLY_BYTES = 16_384


class AccountError(RuntimeError):
    """A permanent request or validation failure with a safe operator message."""


class AccountServiceUnavailable(AccountError):
    """The same account session can retry the request later."""


@dataclass(frozen=True)
class Expiration:
    utc: float
    monotonic: float

    def remaining(self):
        # A wall-clock rollback must not extend a lease that has already aged.
        return min(self.utc - time.time(), self.monotonic - time.monotonic())


@dataclass(frozen=True)
class AccountSession:
    token: str = field(repr=False)
    expiry: Expiration


@dataclass(frozen=True)
class BrokerCredentials:
    host: str
    port: int
    username: str = field(repr=False)
    password: str = field(repr=False)
    client_id: str | None = field(default=None, repr=False)
    expiry: Expiration | None = None
    renew_before: float = 0.0

    def renewal_due(self):
        return self.expiry is not None and self.expiry.remaining() <= self.renew_before

    def expired(self):
        return self.expiry is not None and self.expiry.remaining() <= 0


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def _endpoint(value, scheme, default_port, *, allow_path):
    message = f'Use a valid {scheme}:// endpoint without credentials, query parameters or fragments.'
    if (not isinstance(value, str) or not 1 <= len(value) <= 2048 or
            not value.isascii() or any(ord(char) <= 32 or ord(char) == 127 for char in value) or
            any(char in value for char in '\\?#')):
        raise AccountError(message)
    try:
        url = urlsplit(value)
        port = url.port if url.port is not None else default_port
        if (url.scheme != scheme or not url.hostname or url.username is not None or
                url.password is not None or not 1 <= port <= 65535):
            raise ValueError
    except ValueError:
        raise AccountError(message) from None
    if not allow_path and url.path not in ('', '/'):
        raise AccountError('The broker lease must specify a raw mqtts:// listener.')
    return url.hostname, port


def _expiration(value):
    message = 'The account API returned a missing, invalid or expired deadline.'
    if not isinstance(value, str) or len(value) > 40:
        raise AccountError(message)
    if value.endswith('Z'):
        value = value[:-1] + '+00:00'
    try:
        expires = datetime.fromisoformat(value)
        if expires.utcoffset() != timedelta(0):
            raise ValueError
        utc = expires.timestamp()
    except (ValueError, OverflowError, OSError):
        raise AccountError(message) from None
    received_mono = time.monotonic()
    remaining = utc - time.time()
    if remaining <= 0:
        raise AccountError(message)
    return Expiration(utc, received_mono + remaining)


def _http_error(status, authenticated):
    if 300 <= status < 400:
        return AccountError('The account API redirected the request. Configure its final HTTPS base URL.')
    if status == 401:
        if authenticated:
            return AccountError('The account session expired or was revoked. Restart the gateway to sign in again.')
        return AccountError('Invalid account login or password.')
    if status == 403 and authenticated:
        return AccountError('The account may no longer publish to this device. Check device ownership.')
    if status in (408, 429) or 500 <= status < 600:
        return AccountServiceUnavailable('The account service is temporarily unavailable.')
    return AccountError(f'The account API rejected the request (HTTP {status}).')


class AccountApi:
    def __init__(self, base_url, cafile=None):
        _endpoint(base_url, 'https', 443, allow_path=True)
        self.base_url = base_url.rstrip('/') + '/'
        context = ssl.create_default_context(cafile=str(cafile) if cafile is not None else None)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.opener = build_opener(NoRedirects(), HTTPSHandler(context=context))

    def _post(self, path, body, token=None):
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
        if token is not None:
            headers['Authorization'] = 'Bearer ' + token
        request = Request(self.base_url + path, data=json.dumps(body).encode('utf-8'),
                          headers=headers, method='POST')
        try:
            with self.opener.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
                if response.status != 200:
                    raise _http_error(response.status, authenticated=token is not None)
                raw = response.read(MAX_REPLY_BYTES + 1)
        except HTTPError as error:
            error.close()
            raise _http_error(error.code, authenticated=token is not None) from None
        except URLError as error:
            if isinstance(error.reason, ssl.SSLError):
                raise AccountError('HTTPS connection failed. Check the API CA and certificate hostname.') from None
            raise AccountServiceUnavailable('Could not reach the HTTPS account service.') from None
        except ssl.SSLError:
            raise AccountError('HTTPS connection failed. Check the API CA and certificate hostname.') from None
        except (OSError, HTTPException):
            raise AccountServiceUnavailable('The HTTPS account service connection was interrupted.') from None

        if len(raw) > MAX_REPLY_BYTES:
            raise AccountError('The account API response exceeded its size limit.')
        try:
            result = json.loads(raw)
        except (ValueError, RecursionError):
            raise AccountError('The account API returned invalid JSON.') from None
        if not isinstance(result, dict):
            raise AccountError('The account API returned an invalid response.')
        return result

    def sign_in(self, login, password):
        result = self._post('v1/auth/login', {'login': login, 'password': password})
        token = result.get('accessToken')
        if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
            raise AccountError('The account API returned an invalid session token.')
        return AccountSession(token, _expiration(result.get('expiresAt')))

    def publisher_session(self, session, device_id):
        expected_topics = topics(device_id)
        if session.expiry.remaining() <= 0:
            raise AccountError('The account session expired. Restart the gateway to sign in again.')
        result = self._post(f'v1/devices/{device_id}/publisher-session', {}, token=session.token)
        granted = result.get('topics')
        if (result.get('deviceId') != device_id or not isinstance(granted, list) or
                len(granted) != len(expected_topics) or not all(topic in granted for topic in expected_topics)):
            raise AccountError('The broker lease does not match the selected device and its exact topics.')

        host, port = _endpoint(result.get('url'), 'mqtts', 8883, allow_path=False)
        expiry = _expiration(result.get('expiresAt'))
        if expiry.utc > session.expiry.utc or not 0 < expiry.remaining() <= MAX_LEASE_SECONDS:
            raise AccountError('The broker lease exceeds its allowed lifetime.')
        expiry = Expiration(expiry.utc, min(expiry.monotonic, session.expiry.monotonic))
        remaining = expiry.remaining()
        if remaining <= 0:
            raise AccountError('The account session expired. Restart the gateway to sign in again.')
        client_id = result.get('clientId')
        username = result.get('username')
        password = result.get('password')
        if not (isinstance(client_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', client_id) and
                isinstance(username, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,256}', username) and
                isinstance(password, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,4096}', password)):
            raise AccountError('The account API returned invalid broker credentials.')

        # Leave time to complete the handoff even when the server issues very short leases.
        renew_before = min(30.0, remaining / 3.0)
        return BrokerCredentials(host, port, username, password, client_id, expiry, renew_before)
