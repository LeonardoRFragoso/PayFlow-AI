"""
Tests for Pagar.me webhook hardening — PayFlow Sprint 0.
Mirrors the Asaas webhook hardening suite: Basic Auth validation,
idempotency/duplicates, unknown events, charge not found, payload
sanitization, order.paid reconciliation.
"""
import base64
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.models.charge import Charge, ChargeStatus
from app.providers.pagarme_provider import PagarMePaymentProvider


def _make_provider():
    provider = PagarMePaymentProvider.__new__(PagarMePaymentProvider)
    provider.name = "pagarme"
    return provider


def _basic_header(user: str, password: str) -> dict:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"authorization": f"Basic {token}"}


@pytest.fixture
def webhook_credentials(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "PAGARME_WEBHOOK_USER", "payflow-hooks")
    monkeypatch.setattr(settings, "PAGARME_WEBHOOK_PASSWORD", "hook-secret-123")
    return settings


def test_webhook_valid_basic_auth(webhook_credentials):
    provider = _make_provider()
    headers = _basic_header("payflow-hooks", "hook-secret-123")
    assert provider.validate_webhook(headers, {}) is True


def test_webhook_invalid_password(webhook_credentials):
    provider = _make_provider()
    headers = _basic_header("payflow-hooks", "wrong-password")
    assert provider.validate_webhook(headers, {}) is False


def test_webhook_missing_header(webhook_credentials):
    provider = _make_provider()
    assert provider.validate_webhook({}, {}) is False


def test_webhook_malformed_header(webhook_credentials):
    provider = _make_provider()
    assert provider.validate_webhook({"authorization": "Basic !!!not-base64!!!"}, {}) is False
    assert provider.validate_webhook({"authorization": "Bearer abc"}, {}) is False


def test_webhook_without_configured_credentials_rejects(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "PAGARME_WEBHOOK_USER", None)
    monkeypatch.setattr(settings, "PAGARME_WEBHOOK_PASSWORD", None)
    provider = _make_provider()
    headers = _basic_header("anyone", "anything")
    assert provider.validate_webhook(headers, {}) is False


def test_parse_charge_paid_event():
    provider = _make_provider()
    payload = {
        "id": "hook_1",
        "type": "charge.paid",
        "data": {
            "id": "ch_123",
            "code": "ext-001",
            "amount": 4990,
            "status": "paid",
            "paid_at": "2026-12-15T22:00:00Z",
            "metadata": {"external_reference": "ext-001"},
        },
    }
    event = provider.parse_webhook_event(payload)
    assert event is not None
    assert event["event_type"] == "charge.paid"
    assert event["provider_charge_id"] == "ch_123"
    assert event["status"] == "paid"
    assert event["amount"] == Decimal("49.9")
    assert event["external_reference"] == "ext-001"
    assert event["paid_at"] == "2026-12-15T22:00:00Z"


def test_parse_order_paid_event_uses_first_charge_id():
    provider = _make_provider()
    payload = {
        "id": "hook_2",
        "type": "order.paid",
        "data": {
            "id": "or_123",
            "code": "ext-009",
            "amount": 10000,
            "status": "paid",
            "charges": [{"id": "ch_999", "status": "paid"}],
        },
    }
    event = provider.parse_webhook_event(payload)
    assert event is not None
    assert event["provider_charge_id"] == "ch_999"
    assert event["status"] == "paid"
    assert event["amount"] == Decimal("100")


def test_parse_payment_failed_keeps_status_none():
    provider = _make_provider()
    payload = {
        "id": "hook_3",
        "type": "charge.payment_failed",
        "data": {"id": "ch_123", "amount": 4990, "status": "failed"},
    }
    event = provider.parse_webhook_event(payload)
    assert event is not None
    assert event["status"] is None


def test_parse_unknown_event_returns_none():
    provider = _make_provider()
    payload = {"id": "hook_4", "type": "customer.created", "data": {"id": "cus_1"}}
    assert provider.parse_webhook_event(payload) is None


def test_parse_event_without_id_returns_none():
    provider = _make_provider()
    payload = {"id": "hook_5", "type": "charge.paid", "data": {"status": "paid"}}
    assert provider.parse_webhook_event(payload) is None


def test_parse_sanitizes_raw_data():
    provider = _make_provider()
    payload = {
        "id": "hook_6",
        "type": "charge.paid",
        "data": {
            "id": "ch_123",
            "amount": 1000,
            "status": "paid",
            "api_key": "sk_test_should_be_redacted",
        },
    }
    event = provider.parse_webhook_event(payload)
    assert event is not None
    assert event["raw_data"]["data"]["api_key"] == "[REDACTED]"


# ----------------------------------------------------------------------
# Service-level processing (idempotency / state transitions)
# ----------------------------------------------------------------------

async def _create_charge(db_session, user, org, provider_charge_id, status):
    charge = Charge(
        user_id=user.id,
        organization_id=org.id,
        customer_name="Test",
        amount=Decimal("49.90"),
        provider="pagarme",
        provider_charge_id=provider_charge_id,
        status=status,
        paid_at=datetime.now(timezone.utc) if status == ChargeStatus.PAID else None,
    )
    db_session.add(charge)
    await db_session.commit()
    await db_session.refresh(charge)
    return charge


@pytest.mark.asyncio
async def test_webhook_marks_charge_paid(db_session, sample_user, sample_organization):
    from app.services.charge_service import ChargeService

    charge = await _create_charge(
        db_session, sample_user, sample_organization, "ch_wh1", ChargeStatus.PENDING
    )
    payload = {
        "id": "hook_wh1",
        "type": "charge.paid",
        "data": {"id": "ch_wh1", "amount": 4990, "status": "paid"},
    }
    service = ChargeService(db_session)
    result = await service.process_webhook_payload("pagarme", payload)
    assert result is not None
    assert result.id == charge.id
    assert result.status == ChargeStatus.PAID


@pytest.mark.asyncio
async def test_duplicate_webhook_does_not_reprocess(db_session, sample_user, sample_organization):
    from app.services.charge_service import ChargeService

    charge = await _create_charge(
        db_session, sample_user, sample_organization, "ch_dup1", ChargeStatus.PAID
    )
    original_paid_at = charge.paid_at
    payload = {
        "id": "hook_dup1",
        "type": "charge.paid",
        "data": {"id": "ch_dup1", "amount": 4990, "status": "paid"},
    }
    service = ChargeService(db_session)
    result = await service.process_webhook_payload("pagarme", payload)
    assert result is not None
    assert result.status == ChargeStatus.PAID
    assert result.paid_at == original_paid_at


@pytest.mark.asyncio
async def test_webhook_charge_not_found_returns_none(db_session, sample_user, sample_organization):
    from app.services.charge_service import ChargeService

    payload = {
        "id": "hook_nf1",
        "type": "charge.paid",
        "data": {"id": "ch_ghost", "amount": 1000, "status": "paid"},
    }
    service = ChargeService(db_session)
    result = await service.process_webhook_payload("pagarme", payload)
    assert result is None


@pytest.mark.asyncio
async def test_webhook_canceled_updates_charge(db_session, sample_user, sample_organization):
    from app.services.charge_service import ChargeService

    await _create_charge(
        db_session, sample_user, sample_organization, "ch_cx1", ChargeStatus.PENDING
    )
    payload = {
        "id": "hook_cx1",
        "type": "charge.canceled",
        "data": {"id": "ch_cx1", "amount": 4990, "status": "canceled"},
    }
    service = ChargeService(db_session)
    result = await service.process_webhook_payload("pagarme", payload)
    assert result is not None
    assert result.status == ChargeStatus.CANCELLED
