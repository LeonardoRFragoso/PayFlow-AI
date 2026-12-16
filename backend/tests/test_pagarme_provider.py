"""
Tests for the Pagar.me payment provider — PayFlow Sprint 0.
Covers: Pix/boleto order creation, card via hosted checkout, charge lookup,
cancellation, centavos conversion and the provider factory wiring/guards.
"""
import pytest
from unittest.mock import AsyncMock, MagicMock
from decimal import Decimal

from app.providers.pagarme_provider import (
    PagarMePaymentProvider,
    _PAGARME_STATUS_MAP,
    _to_cents,
    _from_cents,
    _parse_br_phone,
)


def _make_provider():
    provider = PagarMePaymentProvider.__new__(PagarMePaymentProvider)
    provider.name = "pagarme"
    provider._client = MagicMock()
    provider._environment = "test"
    provider._test_mode = True
    return provider


def _pix_order_response():
    return {
        "id": "or_abc",
        "code": "ext-001",
        "status": "pending",
        "charges": [
            {
                "id": "ch_pix001",
                "status": "pending",
                "amount": 10000,
                "last_transaction": {
                    "transaction_type": "pix",
                    "qr_code": "00020126580014br.gov.bcb.pix",
                    "qr_code_url": "https://api.pagar.me/qr/ch_pix001.png",
                },
            }
        ],
    }


def _boleto_order_response():
    return {
        "id": "or_def",
        "code": "ext-002",
        "status": "pending",
        "charges": [
            {
                "id": "ch_bol001",
                "status": "pending",
                "amount": 4990,
                "last_transaction": {
                    "transaction_type": "boleto",
                    "url": "https://api.pagar.me/boleto/ch_bol001",
                    "line": "34191090080000000000000000000000000000000000",
                },
            }
        ],
    }


def test_to_cents_rounds_half_up():
    assert _to_cents(Decimal("49.90")) == 4990
    assert _to_cents(Decimal("0.01")) == 1
    assert _to_cents(Decimal("10.005")) == 1001


def test_from_cents():
    assert _from_cents(4990) == Decimal("49.9")
    assert _from_cents(None) is None
    assert _from_cents("not-a-number") is None


def test_parse_br_phone_variants():
    parsed = _parse_br_phone("+5511999999999")
    assert parsed["mobile_phone"]["country_code"] == "55"
    assert parsed["mobile_phone"]["area_code"] == "11"
    assert parsed["mobile_phone"]["number"] == "999999999"
    assert _parse_br_phone("11999999999")["mobile_phone"]["area_code"] == "11"
    assert _parse_br_phone("123") is None
    assert _parse_br_phone(None) is None


def test_status_map_paid_variants():
    assert _PAGARME_STATUS_MAP["paid"] == "paid"
    assert _PAGARME_STATUS_MAP["overpaid"] == "paid"
    assert _PAGARME_STATUS_MAP["canceled"] == "cancelled"
    assert _PAGARME_STATUS_MAP.get("something_new", "pending") == "pending"


@pytest.mark.asyncio
async def test_create_charge_pix():
    provider = _make_provider()
    provider._client.create_order = AsyncMock(return_value=_pix_order_response())

    result = await provider.create_charge(
        amount=Decimal("100.00"),
        description="Mensalidade",
        customer_name="Cliente Teste",
        customer_phone="+5511999999999",
        external_reference="ext-001",
        billing_type="pix",
    )

    assert result["provider_charge_id"] == "ch_pix001"
    assert result["qr_code"] == "00020126580014br.gov.bcb.pix"
    assert result["payment_link"] == "https://api.pagar.me/qr/ch_pix001.png"
    assert result["status"] == "pending"

    body = provider._client.create_order.call_args.args[0]
    assert body["payments"][0]["payment_method"] == "pix"
    assert body["payments"][0]["pix"]["expires_in"] > 0
    assert body["items"][0]["amount"] == 10000
    assert body["code"] == "ext-001"
    assert body["customer"]["name"] == "Cliente Teste"
    # Test mode includes a generated document so Pix orders validate.
    assert len(body["customer"]["document"]) == 11


@pytest.mark.asyncio
async def test_create_charge_boleto():
    provider = _make_provider()
    provider._client.create_order = AsyncMock(return_value=_boleto_order_response())

    result = await provider.create_charge(
        amount=Decimal("49.90"),
        description="Cobrança boleto",
        customer_name="Cliente Teste",
        external_reference="ext-002",
        due_date="2026-12-20",
        billing_type="boleto",
    )

    assert result["provider_charge_id"] == "ch_bol001"
    assert result["payment_link"] == "https://api.pagar.me/boleto/ch_bol001"
    assert result["provider_bank_slip_url"] == "https://api.pagar.me/boleto/ch_bol001"
    assert result["qr_code"] is None

    body = provider._client.create_order.call_args.args[0]
    assert body["payments"][0]["payment_method"] == "boleto"
    assert body["payments"][0]["boleto"]["due_at"] == "2026-12-20"
    assert body["items"][0]["amount"] == 4990


@pytest.mark.asyncio
async def test_create_charge_credit_card_uses_hosted_checkout():
    provider = _make_provider()
    provider._client.create_payment_link = AsyncMock(
        return_value={"id": "plink_001", "url": "https://checkout.pagar.me/plink_001"}
    )
    provider._client.create_order = AsyncMock()

    result = await provider.create_charge(
        amount=Decimal("99.90"),
        description="Cobrança cartão",
        customer_name="Cliente Teste",
        external_reference="ext-003",
        billing_type="credit_card",
    )

    assert result["provider_charge_id"] == "plink_001"
    assert result["payment_link"] == "https://checkout.pagar.me/plink_001"
    assert result["status"] == "pending"
    provider._client.create_order.assert_not_called()

    body = provider._client.create_payment_link.call_args.args[0]
    assert body["payment_settings"]["accepted_payment_methods"] == ["credit_card"]
    assert body["cart_settings"]["items"][0]["amount"] == 9990
    assert body["order_code"] == "ext-003"


@pytest.mark.asyncio
async def test_get_charge_maps_status_and_amount():
    provider = _make_provider()
    provider._client.get_charge = AsyncMock(
        return_value={"id": "ch_1", "status": "paid", "amount": 4990}
    )
    result = await provider.get_charge("ch_1")
    assert result["status"] == "paid"
    assert result["amount"] == Decimal("49.9")


@pytest.mark.asyncio
async def test_cancel_charge_success():
    provider = _make_provider()
    provider._client.cancel_charge = AsyncMock(return_value={"id": "ch_1", "status": "canceled"})
    assert await provider.cancel_charge("ch_1") is True


# ----------------------------------------------------------------------
# Factory wiring and guards
# ----------------------------------------------------------------------

@pytest.fixture
def pagarme_settings(monkeypatch):
    from app.core.config import settings
    import app.providers.provider_factory as factory

    monkeypatch.setattr(settings, "ENABLE_PAGARME_CHARGE_PROVIDER", True)
    monkeypatch.setattr(settings, "PAGARME_SECRET_KEY", "sk_test_factory")
    monkeypatch.setattr(settings, "ENABLE_DEMO_MODE", False)
    factory._PAYMENT_PROVIDER = None
    yield settings
    factory._PAYMENT_PROVIDER = None


def test_factory_returns_pagarme_provider(pagarme_settings):
    from app.providers.provider_factory import get_payment_provider

    provider = get_payment_provider("pagarme")
    assert isinstance(provider, PagarMePaymentProvider)
    assert provider.name == "pagarme"


def test_factory_pagarme_requires_enable_flag(monkeypatch):
    from app.core.config import settings
    import app.providers.provider_factory as factory
    from app.providers.provider_factory import get_payment_provider

    monkeypatch.setattr(settings, "ENABLE_PAGARME_CHARGE_PROVIDER", False)
    monkeypatch.setattr(settings, "PAGARME_SECRET_KEY", "sk_test_factory")
    factory._PAYMENT_PROVIDER = None
    try:
        with pytest.raises(RuntimeError, match="not enabled"):
            get_payment_provider("pagarme")
    finally:
        factory._PAYMENT_PROVIDER = None


def test_factory_pagarme_blocked_in_demo_mode(monkeypatch):
    from app.core.config import settings
    import app.providers.provider_factory as factory
    from app.providers.provider_factory import get_payment_provider

    monkeypatch.setattr(settings, "ENABLE_PAGARME_CHARGE_PROVIDER", True)
    monkeypatch.setattr(settings, "PAGARME_SECRET_KEY", "sk_test_factory")
    monkeypatch.setattr(settings, "ENABLE_DEMO_MODE", True)
    factory._PAYMENT_PROVIDER = None
    try:
        with pytest.raises(RuntimeError, match="Demo mode"):
            get_payment_provider("pagarme")
    finally:
        factory._PAYMENT_PROVIDER = None
