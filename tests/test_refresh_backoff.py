import time
from unittest import mock

from oauth2_client.credentials_manager import ServiceInformation, OAuthError
from requests import RequestException

from psa_car_controller.psa import oauth


def _manager():
    return oauth.OpenIdCredentialManager(ServiceInformation("a", "b", "c", "d", []))


def test_backoff_after_invalid_grant_skips_calls_and_quota():
    m = _manager()
    with mock.patch.object(m, "_refresh_token", side_effect=OAuthError(400, "invalid_grant")) as refresh:
        assert m.refresh_token_now() is False
        assert refresh.call_count == 1
        for _ in range(50):  # in backoff: no network call, no rate-limit slot used, no exception
            assert m.refresh_token_now() is False
        assert refresh.call_count == 1
        m._refresh_blocked_until = time.monotonic() - 1
        m.refresh_token_now()
        assert refresh.call_count == 2 and m._refresh_failures == 2
        assert 100 < m._refresh_blocked_until - time.monotonic() <= 120


def test_backoff_capped_and_reset():
    m = _manager()
    m._refresh_failures = 30
    m._register_refresh_failure()
    assert m._refresh_blocked_until - time.monotonic() <= oauth.REFRESH_BACKOFF_MAX_S
    with mock.patch.object(m, "_refresh_token"):
        m._reset_refresh_backoff()
        assert m.refresh_token_now() is True and m._refresh_failures == 0


def test_backoff_after_network_errors():
    m = _manager()
    with mock.patch.object(m, "_refresh_token", side_effect=RequestException("x")), \
            mock.patch.object(oauth.time, "sleep"):
        assert m.refresh_token_now() is False
        assert m._refresh_failures == 1
