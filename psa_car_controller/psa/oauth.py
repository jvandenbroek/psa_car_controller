import logging
import hashlib
import secrets
import base64
import threading
import time
from typing import Tuple

from http import HTTPStatus
from typing import Optional

from oauth2_client.credentials_manager import CredentialManager, ServiceInformation, OAuthError
from requests import Response, RequestException

from psa_car_controller.common.utils import rate_limit, TIMEOUT_IN_S
from psa_car_controller.psa import connected_car_api
from psa_car_controller.psa.connected_car_api import ApiClient
from psa_car_controller.psa.connected_car_api.rest import ApiException

logger = logging.getLogger(__name__)

# Exponential backoff for failed token refreshes (shared by main and remote path: same grant).
# 1 min, 2, 4, ... capped at 6 h. Reset on a successful refresh or a new login.
REFRESH_BACKOFF_BASE_S = 60
REFRESH_BACKOFF_MAX_S = 6 * 3600


def generate_sha256_pkce(length: int) -> Tuple[str, str]:
    if not (43 <= length <= 128):
        raise ValueError("Invalid length: %d" % length)
    verifier = secrets.token_urlsafe(length)
    encoded = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest())
    challenge = encoded.decode('ascii')[:-1]
    return verifier, challenge


class OpenIdCredentialManager(CredentialManager):
    @staticmethod
    def create(service_information: ServiceInformation, scheme: str, country_code: str,
               proxies: Optional[dict] = None):
        manager = OpenIdCredentialManager(service_information, proxies)
        manager.redirect_uri = scheme + "://oauth2redirect/" + country_code.lower()
        return manager

    def __init__(self, service_information: ServiceInformation, proxies: Optional[dict] = None):
        super().__init__(service_information, proxies)
        self.refresh_callbacks = []
        self.code_verifier = None
        self.redirect_uri = None
        self._backoff_lock = threading.Lock()
        self._refresh_failures = 0
        self._refresh_blocked_until = 0.0

    def _grant_password_request_realm(self, login: str, password: str, realm: str) -> dict:
        return {"grant_type": 'password', "username": login, "scope": ' '.join(self.service_information.scopes),
                "password": password, "realm": realm}

    def generate_redirect_url(self):
        self.code_verifier, code_challenge = generate_sha256_pkce(64)
        return self.generate_authorize_url(self.redirect_uri, secrets.token_urlsafe(16),
                                           code_challenge=code_challenge, code_challenge_method="S256")

    def connect_with_code(self, code: str):
        if len(code) != 36:
            raise ValueError(f"Invalid code length: {len(code)} (expected 36)")
        self._token_request({"grant_type": 'authorization_code', "code": code,
                             "redirect_uri": self.redirect_uri, "code_verifier": self.code_verifier},
                            False)
        self._reset_refresh_backoff()

    @staticmethod
    def _is_token_expired(response: Response) -> bool:
        if response.status_code == HTTPStatus.UNAUTHORIZED.value:
            logger.info("token expired, renew")
            try:
                json_data = response.json()
                return json_data.get('moreInformation') == 'Token is invalid'
            except ValueError:
                return False
        else:
            return False

    @property
    def access_token(self):
        return self._access_token

    def _reset_refresh_backoff(self):
        with self._backoff_lock:
            self._refresh_failures = 0
            self._refresh_blocked_until = 0.0

    def _refresh_in_backoff(self) -> bool:
        with self._backoff_lock:
            remaining = self._refresh_blocked_until - time.monotonic()
        if remaining > 0:
            logger.debug("token refresh in backoff, %d s remaining", remaining)
            return True
        return False

    def _register_refresh_failure(self):
        with self._backoff_lock:
            self._refresh_failures += 1
            delay = min(REFRESH_BACKOFF_BASE_S * 2 ** (self._refresh_failures - 1), REFRESH_BACKOFF_MAX_S)
            self._refresh_blocked_until = time.monotonic() + delay
            failures = self._refresh_failures
        logger.warning("token refresh failed %d time(s) in a row, next attempt in %d s", failures, delay)

    # The backoff check sits outside the rate-limit decorator so skipped attempts don't use up quota.
    def refresh_token_now(self):
        if self._refresh_in_backoff():
            return False
        return self._refresh_token_now_limited()

    @rate_limit(6, 1800)
    def _refresh_token_now_limited(self):
        return self._refresh_token_now()

    # Separate quota from refresh_token_now: this one is only used as a prerequisite step
    # inside the remote-services token refresh (RemoteClient._refresh_remote_token), which
    # runs repeatedly while a vehicle is charging. Sharing one semaphore between that and the
    # main login/reconnect flow let a broken remote token exhaust the quota needed to recover
    # the main API token, turning a temporary remote-token hiccup into a multi-day lockout.
    def refresh_token_for_remote(self):
        if self._refresh_in_backoff():
            return False
        return self._refresh_token_for_remote_limited()

    @rate_limit(6, 1800)
    def _refresh_token_for_remote_limited(self):
        return self._refresh_token_now()

    def _refresh_token_now(self):
        try:
            self._refresh_token()
            for refresh_callback in self.refresh_callbacks:
                refresh_callback()
            self._reset_refresh_backoff()
            return True
        except RequestException as e:
            logger.error("Can't refresh token %s", e)
            self._register_refresh_failure()
        except OAuthError:
            # e.g. 400 invalid_grant: keep propagating (callers handle it), but back off first
            self._register_refresh_failure()
            raise
        return False

    def request(self, method, url, **kwargs):  # pylint: disable=W0221
        if "timeout" not in kwargs:
            kwargs["timeout"] = TIMEOUT_IN_S
        return super().request(method, url, **kwargs)


class Oauth2PSACCApiConfig(connected_car_api.Configuration):
    def __init__(self):
        super().__init__()
        self.refresh_callback = lambda: True

    def set_refresh_callback(self, callback):
        self.refresh_callback = callback


class OauthAPIClient(ApiClient):
    # pylint: disable=no-member,too-many-arguments,too-many-positional-arguments
    def call_api(self, resource_path, method,
                 path_params=None, query_params=None, header_params=None,
                 body=None, post_params=None, files=None,
                 response_type=None, auth_settings=None, async_req=None,
                 _return_http_data_only=None, collection_formats=None,
                 _preload_content=True, _request_timeout=None):
        _request_timeout = _request_timeout or TIMEOUT_IN_S
        for _ in range(0, 2):
            try:
                if not async_req:
                    return self._ApiClient__call_api(resource_path, method,
                                                     path_params, query_params, header_params,
                                                     body, post_params, files,
                                                     response_type, auth_settings,
                                                     _return_http_data_only, collection_formats,
                                                     _preload_content, _request_timeout)
                return self.pool.apply_async(self.__call_api, (resource_path,
                                                               method, path_params, query_params,
                                                               header_params, body,
                                                               post_params, files,
                                                               response_type, auth_settings,
                                                               _return_http_data_only,
                                                               collection_formats,
                                                               _preload_content, _request_timeout))
            except ApiException as e:
                if e.reason == 'Unauthorized':
                    self.configuration.refresh_callback()
                else:
                    raise e
        return None
