"""SseClient error handling with a fake HTTP session (no network, no curl_cffi)."""
import importlib.util
import json
import pathlib

import pytest

_PATH = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "sse_energy" / "client.py"
_spec = importlib.util.spec_from_file_location("sse_client_pure", _PATH)
client = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(client)

START = {"temporaryAccessToken": "t", "nextStep": {"usernamePasswordMethod": {"secretPayload": "s"}}}
TOKEN = {"accessToken": {"token_type": "Bearer", "access_token": "a", "expires_in": 7199}}


class _Response:
    def __init__(self, status, body):
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self):
        return json.loads(self.text)


@pytest.fixture
def make(monkeypatch):
    monkeypatch.setattr(client.time, "sleep", lambda _s: None)

    def _make(**routes):
        """routes: start / authenticate / data -> (status, body)"""
        routes = {"start": (200, START), "authenticate": (200, TOKEN), "data": (200, {}), **routes}
        calls = []

        class Session:
            def request(self, method, url, **_kw):
                key = url.rsplit("/", 1)[-1]
                key = key if key in routes else "data"
                calls.append(key)
                return _Response(*routes[key])

            def close(self):
                pass

        monkeypatch.setattr(client.SseClient, "_new_session", lambda self: Session())
        return client.SseClient("u", "p", "X", "https://h/api", "https://h/auth"), calls

    return _make


def test_rejected_credentials_raise_auth_error(make):
    c, calls = make(authenticate=(401, {}))
    with pytest.raises(client.SseAuthError):
        c.ensure_login()
    assert calls.count("authenticate") == 1  # never retried: repeated failures may lock the account


def test_blocked_login_start_is_not_a_credentials_problem(make):
    c, _ = make(start=(403, {}))
    with pytest.raises(client.SseError) as err:
        c.ensure_login()
    assert not isinstance(err.value, client.SseAuthError)


def test_forbidden_data_after_successful_login_is_not_a_credentials_problem(make):
    c, calls = make(data=(403, {}))
    with pytest.raises(client.SseError) as err:
        c.fetch_balance()
    assert not isinstance(err.value, client.SseAuthError)
    assert calls.count("authenticate") == 2  # logged in again once


def test_return_code_in_ok_response_is_an_error(make):
    c, _ = make(data=(200, {"payments": [], "returnCode": "E006"}))
    with pytest.raises(client.SseError, match="E006"):
        c.fetch_payments("2020-01-01", "2026-01-01")
