"""
Tests for the Pagar.me HTTP client — PayFlow Sprint 0.
Covers: Basic auth header, missing key, test key in production guard,
error mapping, retry on 5xx, log sanitization.
"""
import base64

import httpx
import pytest

from app.integrations.pagarme_client import (
    PagarMeClient,
    PagarMeApiError,
    _sanitize_for_log,
)


class _FakeResponse:
    def __init__(self, status_code, json_data=None, text=""):
        self.status_code = status_code
        self._json = json_data
        self.text = text
        self.content = b"{}" if json_data is not None else b""

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json


class _FakeAsyncClient:
    """Minimal stand-in for httpx.AsyncClient with a scripted response queue."""

    responses = []
    requests = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def request(self, method, url, json=None, params=None, headers=None):
        type(self).requests.append(
            {"method": method, "url": url, "json": json, "headers": headers}
        )
        return type(self).responses.pop(0)


@pytest.fixture
def fake_http(monkeypatch):
    _FakeAsyncClient.responses = []
    _FakeAsyncClient.requests = []
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    return _FakeAsyncClient


def test_missing_secret_key_raises():
    with pytest.raises(PagarMeApiError):
        PagarMeClient(secret_key="")


def test_basic_auth_header_uses_secret_key_as_username():
    client = PagarMeClient(secret_key="sk_test_abc123")
    expected = "Basic " + base64.b64encode(b"sk_test_abc123:").decode("ascii")
    assert client._headers["Authorization"] == expected


def test_test_key_rejected_in_production(monkeypatch):
    from app.core.config import settings

    old = settings.ENVIRONMENT
    try:
        settings.ENVIRONMENT = "production"
        with pytest.raises(PagarMeApiError, match="test key"):
            PagarMeClient(secret_key="sk_test_abc123")
    finally:
        settings.ENVIRONMENT = old


@pytest.mark.asyncio
async def test_create_order_posts_to_orders_endpoint(fake_http):
    fake_http.responses = [_FakeResponse(200, {"id": "or_1", "charges": []})]
    client = PagarMeClient(secret_key="sk_test_abc123")
    result = await client.create_order({"items": []})
    assert result["id"] == "or_1"
    req = fake_http.requests[0]
    assert req["method"] == "POST"
    assert req["url"].endswith("/orders")
    assert req["headers"]["Authorization"].startswith("Basic ")


@pytest.mark.asyncio
async def test_api_error_4xx_raises_with_status(fake_http):
    fake_http.responses = [
        _FakeResponse(422, {"errors": {"amount": ["invalid"]}}, text="unprocessable")
    ]
    client = PagarMeClient(secret_key="sk_test_abc123")
    with pytest.raises(PagarMeApiError) as exc_info:
        await client.create_order({"items": []})
    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_retry_on_5xx_then_success(fake_http):
    fake_http.responses = [
        _FakeResponse(500, None, text="boom"),
        _FakeResponse(200, {"id": "ch_1", "status": "pending"}),
    ]
    client = PagarMeClient(secret_key="sk_test_abc123")
    result = await client.get_charge("ch_1")
    assert result["id"] == "ch_1"
    assert len(fake_http.requests) == 2


@pytest.mark.asyncio
async def test_cancel_charge_uses_cancel_endpoint(fake_http):
    fake_http.responses = [_FakeResponse(200, {"id": "ch_1", "status": "canceled"})]
    client = PagarMeClient(secret_key="sk_test_abc123")
    result = await client.cancel_charge("ch_1")
    assert result["status"] == "canceled"
    assert fake_http.requests[0]["url"].endswith("/charges/ch_1/cancel")


def test_sanitize_redacts_card_and_secret_keys():
    data = {
        "card": {"number": "4111111111111111", "cvv": "123", "holder_name": "Test"},
        "api_key": "sk_test_should_not_leak",
        "amount": 1000,
    }
    sanitized = _sanitize_for_log(data)
    assert sanitized["card"]["number"] == "[REDACTED]"
    assert sanitized["card"]["cvv"] == "[REDACTED]"
    assert sanitized["card"]["holder_name"] == "Test"
    assert sanitized["api_key"] == "[REDACTED]"
    assert sanitized["amount"] == 1000
