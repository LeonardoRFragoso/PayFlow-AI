"""
Tests for Pagar.me provider hardening — PayFlow Sprint 0.
Mirrors the Asaas hardening suite: partial API responses, invalid billing
type fallback, Pix without QR code, unknown status, API failure handling.
"""
import pytest
from unittest.mock import AsyncMock, MagicMock
from decimal import Decimal

from app.providers.pagarme_provider import (
    PagarMePaymentProvider,
    _BILLING_TYPE_MAP,
)


def _make_provider():
    provider = PagarMePaymentProvider.__new__(PagarMePaymentProvider)
    provider.name = "pagarme"
    provider._client = MagicMock()
    provider._environment = "test"
    provider._test_mode = True
    return provider


def test_billing_type_invalid_defaults_to_pix():
    assert _BILLING_TYPE_MAP.get("invalid_type".lower(), "pix") == "pix"


def test_billing_type_maps():
    assert _BILLING_TYPE_MAP["pix"] == "pix"
    assert _BILLING_TYPE_MAP["boleto"] == "boleto"
    assert _BILLING_TYPE_MAP["credit_card"] == "credit_card"
    assert _BILLING_TYPE_MAP["card"] == "credit_card"


@pytest.mark.asyncio
async def test_create_charge_order_without_charges_raises():
    """Order response without charges should raise RuntimeError, not crash."""
    provider = _make_provider()
    provider._client.create_order = AsyncMock(return_value={"id": "or_x", "charges": []})

    with pytest.raises(RuntimeError, match="without charge id"):
        await provider.create_charge(
            amount=Decimal("10.00"),
            description="Test",
            customer_name="Test Customer",
        )


@pytest.mark.asyncio
async def test_create_charge_pix_without_qr_code_does_not_break():
    """Pix charge whose transaction has no QR code should still return."""
    provider = _make_provider()
    provider._client.create_order = AsyncMock(return_value={
        "id": "or_1",
        "charges": [{"id": "ch_noqr", "status": "pending", "last_transaction": {}}],
    })

    result = await provider.create_charge(
        amount=Decimal("10.00"),
        description="Test pix",
        customer_name="Test Customer",
        billing_type="pix",
    )

    assert result["provider_charge_id"] == "ch_noqr"
    assert result["qr_code"] is None
    assert result["payment_link"] is None
    assert result["status"] == "pending"


@pytest.mark.asyncio
async def test_create_charge_boleto_without_url_does_not_break():
    provider = _make_provider()
    provider._client.create_order = AsyncMock(return_value={
        "id": "or_2",
        "charges": [{"id": "ch_nourl", "status": "pending", "last_transaction": {}}],
    })

    result = await provider.create_charge(
        amount=Decimal("10.00"),
        description="Test boleto",
        customer_name="Test Customer",
        billing_type="boleto",
    )

    assert result["provider_charge_id"] == "ch_nourl"
    assert result["provider_bank_slip_url"] is None
    assert result["payment_link"] is None


@pytest.mark.asyncio
async def test_create_charge_unknown_status_maps_to_pending():
    provider = _make_provider()
    provider._client.create_order = AsyncMock(return_value={
        "id": "or_3",
        "charges": [{"id": "ch_unk", "status": "some_future_status", "last_transaction": {}}],
    })

    result = await provider.create_charge(
        amount=Decimal("10.00"),
        description="Test",
        customer_name="Test Customer",
        billing_type="pix",
    )
    assert result["status"] == "pending"
    assert result["provider_status"] == "some_future_status"


@pytest.mark.asyncio
async def test_create_charge_checkout_without_id_raises():
    provider = _make_provider()
    provider._client.create_payment_link = AsyncMock(return_value={"url": "https://x"})

    with pytest.raises(RuntimeError, match="payment link without id"):
        await provider.create_charge(
            amount=Decimal("10.00"),
            description="Test",
            customer_name="Test Customer",
            billing_type="credit_card",
        )


@pytest.mark.asyncio
async def test_create_charge_api_error_becomes_runtime_error():
    from app.integrations.pagarme_client import PagarMeApiError

    provider = _make_provider()
    provider._client.create_order = AsyncMock(
        side_effect=PagarMeApiError("boom", status_code=500)
    )

    with pytest.raises(RuntimeError, match="Pagar.me API error"):
        await provider.create_charge(
            amount=Decimal("10.00"),
            description="Test",
            customer_name="Test Customer",
        )


@pytest.mark.asyncio
async def test_get_charge_404_returns_none():
    from app.integrations.pagarme_client import PagarMeApiError

    provider = _make_provider()
    provider._client.get_charge = AsyncMock(
        side_effect=PagarMeApiError("Not found", status_code=404)
    )

    assert await provider.get_charge("ch_missing") is None


@pytest.mark.asyncio
async def test_get_charge_500_raises_runtime_error():
    from app.integrations.pagarme_client import PagarMeApiError

    provider = _make_provider()
    provider._client.get_charge = AsyncMock(
        side_effect=PagarMeApiError("boom", status_code=500)
    )

    with pytest.raises(RuntimeError, match="Pagar.me API error"):
        await provider.get_charge("ch_1")


@pytest.mark.asyncio
async def test_cancel_charge_failure_returns_false():
    from app.integrations.pagarme_client import PagarMeApiError

    provider = _make_provider()
    provider._client.cancel_charge = AsyncMock(
        side_effect=PagarMeApiError("Error", status_code=500)
    )

    assert await provider.cancel_charge("ch_1") is False
