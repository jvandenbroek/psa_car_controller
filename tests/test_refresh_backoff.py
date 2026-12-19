import time
from unittest import mock
from oauth2_client.credentials_manager import ServiceInformation, OAuthError
from requests import RequestException
from psa_car_controller.psa import oauth
from psa_car_controller.common.utils import RateLimitException



def test_refresh_backoff():
    si = ServiceInformation("a","b","c","d",[])
    m = oauth.OpenIdCredentialManager(si)
    calls = []
    def fail_grant(*a, **k): calls.append(1); raise OAuthError(400, "invalid_grant")
    with mock.patch.object(m, "_refresh_token", side_effect=fail_grant):
        try: m.refresh_token_now(); assert False
        except OAuthError: pass
        assert len(calls) == 1
        for _ in range(20):                       # in backoff: no network call, no rate-limit slot used, no exception
            assert m.refresh_token_now() is False
            assert m.refresh_token_for_remote() is False
        assert len(calls) == 1
        m._refresh_blocked_until = time.monotonic() - 1   # backoff elapsed
        try: m.refresh_token_now()
        except OAuthError: pass
        assert len(calls) == 2 and m._refresh_failures == 2
        delay = m._refresh_blocked_until - time.monotonic(); assert 100 < delay <= 120, delay
        m._refresh_failures = 30; m._register_refresh_failure()
        assert m._refresh_blocked_until - time.monotonic() <= oauth.REFRESH_BACKOFF_MAX_S
    with mock.patch.object(m, "_refresh_token", side_effect=RequestException("x")):
        m._reset_refresh_backoff(); assert m.refresh_token_now() is False and m._refresh_failures == 1
    with mock.patch.object(m, "_refresh_token"):
        m._reset_refresh_backoff(); assert m.refresh_token_now() is True and m._refresh_failures == 0
    # rate limit slots untouched during backoff
    m._register_refresh_failure()
    for _ in range(50): m.refresh_token_now()   # would raise RateLimitException if slots were consumed

