"""
Tests for the Pagar.me billing provider — PayFlow Sprint 0.2.
Covers: plan mirroring, subscription lifecycle (create/change/cancel/
reactivate), webhook parsing, factory wiring, and the SaaS billing service
integration (entitlements + billing webhooks + approved plan ladder).
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.billing_providers.pagarme_billing_provider import PagarMeBillingProvider
from app.models.billing import BillingProvider as BillingProviderEnum, SubscriptionStatus


class FakePagarMeClient:
    """In-memory stand-in for PagarMeClient (plans + subscriptions)."""

    def __init__(self):
        self.plans = {}
        self.subscriptions = {}
        self.create_plan_calls = 0
        self._plan_seq = 0
        self._sub_seq = 0

    async def create_plan(self, body):
        self.create_plan_calls += 1
        self._plan_seq += 1
        plan_id = f"plan_fake_{self._plan_seq}"
        self.plans[plan_id] = body
        return {"id": plan_id, **body}

    async def create_subscription(self, body):
        self._sub_seq += 1
        sub_id = f"sub_fake_{self._sub_seq}"
        now = datetime.now(timezone.utc)
        record = {
            "id": sub_id,
            "status": "active",
            "plan_id": body.get("plan_id"),
            "current_cycle": {
                "start_at": now.isoformat(),
                "end_at": (now + timedelta(days=30)).isoformat(),
            },
            **body,
        }
        self.subscriptions[sub_id] = record
        return record

    async def get_subscription(self, subscription_id):
        return self.subscriptions[subscription_id]

    async def update_subscription(self, subscription_id, body):
        record = self.subscriptions[subscription_id]
        record.update(body)
        record["status"] = "active"
        return record

    async def cancel_subscription(self, subscription_id, cancel_pending_invoices=True):
        record = self.subscriptions[subscription_id]
        record["status"] = "canceled"
        return record


@pytest.fixture
def fake_client(monkeypatch):
    client = FakePagarMeClient()
    monkeypatch.setattr(
        "app.integrations.pagarme_client.PagarMeClient", lambda *a, **kw: client
    )
    return client


@pytest.fixture
def pagarme_billing_settings(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "PAGARME_SECRET_KEY", "sk_test_billing")
    monkeypatch.setattr(settings, "ENABLE_DEMO_MODE", False)
    monkeypatch.setattr(settings, "PAYFLOW_BILLING_PROVIDER", "pagarme")
    return settings


def _make_provider(fake_client):
    provider = PagarMeBillingProvider.__new__(PagarMeBillingProvider)
    provider._client = fake_client
    provider._environment = "test"
    provider._plan_ids = {}
    provider._subscriptions = {}
    return provider


# ----------------------------------------------------------------------
# Provider contract
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_subscription_mirrors_plan_once(fake_client):
    provider = _make_provider(fake_client)

    result = await provider.create_subscription("pro", organization_id=42)
    assert result["provider_subscription_id"].startswith("sub_fake_")
    assert result["status"] == "active"
    assert fake_client.create_plan_calls == 1

    # Second subscription on the same plan reuses the mirrored Pagar.me plan.
    await provider.create_subscription("pro", organization_id=43)
    assert fake_client.create_plan_calls == 1

    plan_body = next(iter(fake_client.plans.values()))
    assert plan_body["metadata"]["payflow_plan_code"] == "pro"
    assert plan_body["items"][0]["pricing_scheme"]["price"] == 9990  # R$ 99,90


@pytest.mark.asyncio
async def test_create_subscription_unknown_plan_raises(fake_client):
    provider = _make_provider(fake_client)
    with pytest.raises(ValueError, match="Unknown local plan code"):
        await provider.create_subscription("plano_inexistente", organization_id=1)


@pytest.mark.asyncio
async def test_cancel_subscription(fake_client):
    provider = _make_provider(fake_client)
    created = await provider.create_subscription("essencial", organization_id=7)
    result = await provider.cancel_subscription(created["provider_subscription_id"])
    assert result["status"] == "cancelled"
    assert fake_client.subscriptions[created["provider_subscription_id"]]["status"] == "canceled"


@pytest.mark.asyncio
async def test_change_plan_updates_pagarme_plan(fake_client):
    provider = _make_provider(fake_client)
    created = await provider.create_subscription("essencial", organization_id=7)
    result = await provider.change_plan(created["provider_subscription_id"], "empresas")
    assert result["plan_code"] == "empresas"
    record = fake_client.subscriptions[created["provider_subscription_id"]]
    assert record["plan_id"] == provider._plan_ids["empresas"]


@pytest.mark.asyncio
async def test_reactivate_recreates_subscription(fake_client):
    provider = _make_provider(fake_client)
    created = await provider.create_subscription("pro", organization_id=9)
    await provider.cancel_subscription(created["provider_subscription_id"])
    result = await provider.reactivate_subscription(created["provider_subscription_id"])
    assert result["status"] == "active"
    assert result["provider_subscription_id"] != created["provider_subscription_id"]


@pytest.mark.asyncio
async def test_reactivate_unknown_subscription_raises(fake_client):
    provider = _make_provider(fake_client)
    with pytest.raises(RuntimeError, match="Cannot reactivate unknown"):
        await provider.reactivate_subscription("sub_unknown")


def test_parse_webhook_subscription_event():
    provider = PagarMeBillingProvider.__new__(PagarMeBillingProvider)
    payload = {
        "id": "hook_b1",
        "type": "subscription.canceled",
        "data": {"id": "sub_1", "status": "canceled"},
    }
    event = provider.parse_webhook_event(payload)
    assert event["provider_subscription_id"] == "sub_1"
    assert event["status"] == "cancelled"
    assert event["provider_event_id"] == "hook_b1"


def test_parse_webhook_charge_event_uses_subscription_id():
    provider = PagarMeBillingProvider.__new__(PagarMeBillingProvider)
    payload = {
        "id": "hook_b2",
        "type": "charge.payment_failed",
        "data": {"id": "ch_1", "subscription_id": "sub_9", "status": "failed"},
    }
    event = provider.parse_webhook_event(payload)
    assert event["provider_subscription_id"] == "sub_9"


def test_parse_webhook_without_subscription_returns_none():
    provider = PagarMeBillingProvider.__new__(PagarMeBillingProvider)
    payload = {"id": "hook_b3", "type": "charge.paid", "data": {"id": "ch_1"}}
    assert provider.parse_webhook_event(payload) is None


def test_factory_returns_pagarme_billing_provider(pagarme_billing_settings, fake_client):
    from app.billing_providers.factory import get_billing_provider

    provider = get_billing_provider()
    assert isinstance(provider, PagarMeBillingProvider)
    assert provider.name == "pagarme"


def test_factory_pagarme_billing_requires_key(monkeypatch):
    from app.core.config import settings
    from app.billing_providers.factory import get_billing_provider

    monkeypatch.setattr(settings, "PAGARME_SECRET_KEY", None)
    monkeypatch.setattr(settings, "ENABLE_DEMO_MODE", False)
    with pytest.raises(ValueError, match="PAGARME_SECRET_KEY"):
        get_billing_provider("pagarme")


# ----------------------------------------------------------------------
# Approved plan ladder (Léo, 2026-12-15)
# ----------------------------------------------------------------------

class TestApprovedPlanLadder:
    @pytest.mark.asyncio
    async def test_approved_prices_and_limits(self, db_session):
        from app.services.saas_billing_service import SaaSBillingService

        service = SaaSBillingService(db_session)
        await service.seed_plans()

        free = await service.get_plan_by_code("free")
        assert free.price_monthly == Decimal("0.00")
        assert free.max_charges_per_month == 20

        essencial = await service.get_plan_by_code("essencial")
        assert essencial.price_monthly == Decimal("49.90")
        assert essencial.max_charges_per_month == 150

        pro = await service.get_plan_by_code("pro")
        assert pro.price_monthly == Decimal("99.90")
        assert pro.max_charges_per_month == 500

        empresas = await service.get_plan_by_code("empresas")
        assert empresas.price_monthly == Decimal("199.90")
        assert empresas.max_charges_per_month == 2000


# ----------------------------------------------------------------------
# Service integration: entitlements follow the Pagar.me subscription
# ----------------------------------------------------------------------

@pytest.fixture
async def pagarme_service(db_session, pagarme_billing_settings, fake_client):
    from app.services.saas_billing_service import SaaSBillingService

    service = SaaSBillingService(db_session)
    await service.seed_plans()
    return service


@pytest.fixture
async def billing_org(db_session):
    """Organization with a user/owner and NO billing subscription yet."""
    from app.models import User
    from app.models.organization import Organization, OrganizationMember, OrganizationRole

    user = User(
        name="Billing Owner",
        email="billing-owner@example.com",
        hashed_password="hashed",
        phone_number="+5511977777777",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    org = Organization(
        name="Billing Org",
        slug=f"billing-org-{user.id}",
        owner_user_id=user.id,
    )
    db_session.add(org)
    await db_session.flush()
    db_session.add(OrganizationMember(
        organization_id=org.id,
        user_id=user.id,
        role=OrganizationRole.OWNER,
        active=True,
        joined_at=datetime.now(timezone.utc),
    ))
    await db_session.commit()
    await db_session.refresh(org)
    return org


@pytest.mark.asyncio
async def test_service_create_subscription_records_pagarme(
    pagarme_service, billing_org
):
    sub = await pagarme_service.create_subscription(billing_org.id, "pro")
    assert sub.billing_provider == BillingProviderEnum.PAGARME
    assert sub.provider_subscription_id is not None
    assert sub.status == SubscriptionStatus.ACTIVE

    entitlements = await pagarme_service.get_entitlements(billing_org.id)
    assert entitlements["plan"] == "pro"
    assert entitlements["max_charges_per_month"] == 500


@pytest.mark.asyncio
async def test_service_upgrade_downgrade_cancel_flow(
    pagarme_service, billing_org
):
    org_id = billing_org.id
    sub = await pagarme_service.create_subscription(org_id, "pro")

    upgraded = await pagarme_service.change_plan(org_id, "empresas")
    assert upgraded.status == SubscriptionStatus.ACTIVE
    entitlements = await pagarme_service.get_entitlements(org_id)
    assert entitlements["max_charges_per_month"] == 2000

    downgraded = await pagarme_service.change_plan(org_id, "essencial")
    assert downgraded.status == SubscriptionStatus.ACTIVE
    entitlements = await pagarme_service.get_entitlements(org_id)
    assert entitlements["max_charges_per_month"] == 150

    cancelled = await pagarme_service.cancel_subscription(org_id)
    assert cancelled.status == SubscriptionStatus.CANCELLED
    entitlements = await pagarme_service.get_entitlements(org_id)
    assert entitlements["plan"] == "free"
    assert sub.id == cancelled.id


@pytest.mark.asyncio
async def test_service_billing_webhook_paid_and_failed(
    pagarme_service, billing_org
):
    org_id = billing_org.id
    sub = await pagarme_service.create_subscription(org_id, "pro")
    provider_sub_id = sub.provider_subscription_id

    failed = await pagarme_service.process_billing_webhook(
        "pagarme",
        {
            "id": "hook_fail_1",
            "type": "charge.payment_failed",
            "data": {"id": "ch_cycle1", "subscription_id": provider_sub_id, "status": "failed"},
        },
    )
    assert failed.status == SubscriptionStatus.PAST_DUE
    # Grace: entitlements stay on the paid plan, data is not deleted.
    entitlements = await pagarme_service.get_entitlements(org_id)
    assert entitlements["plan"] == "pro"

    paid = await pagarme_service.process_billing_webhook(
        "pagarme",
        {
            "id": "hook_paid_1",
            "type": "charge.paid",
            "data": {"id": "ch_cycle2", "subscription_id": provider_sub_id, "status": "paid"},
        },
    )
    assert paid.status == SubscriptionStatus.ACTIVE


@pytest.mark.asyncio
async def test_service_billing_webhook_cancel_downgrades_to_free(
    pagarme_service, billing_org
):
    org_id = billing_org.id
    sub = await pagarme_service.create_subscription(org_id, "pro")

    result = await pagarme_service.process_billing_webhook(
        "pagarme",
        {
            "id": "hook_cancel_1",
            "type": "subscription.canceled",
            "data": {"id": sub.provider_subscription_id, "status": "canceled"},
        },
    )
    assert result.status == SubscriptionStatus.CANCELLED
    entitlements = await pagarme_service.get_entitlements(org_id)
    assert entitlements["plan"] == "free"
    assert entitlements["max_charges_per_month"] == 20


@pytest.mark.asyncio
async def test_service_billing_webhook_is_idempotent(
    pagarme_service, billing_org
):
    org_id = billing_org.id
    sub = await pagarme_service.create_subscription(org_id, "pro")
    payload = {
        "id": "hook_dup_1",
        "type": "charge.payment_failed",
        "data": {"id": "ch_cycle1", "subscription_id": sub.provider_subscription_id, "status": "failed"},
    }

    first = await pagarme_service.process_billing_webhook("pagarme", payload)
    second = await pagarme_service.process_billing_webhook("pagarme", payload)
    assert first.status == SubscriptionStatus.PAST_DUE
    assert second.status == SubscriptionStatus.PAST_DUE

    events = await pagarme_service.get_billing_events(org_id)
    dup_events = [e for e in events if e.provider_event_id == "hook_dup_1"]
    assert len(dup_events) == 1


@pytest.mark.asyncio
async def test_service_billing_webhook_unknown_subscription(
    pagarme_service, billing_org
):
    result = await pagarme_service.process_billing_webhook(
        "pagarme",
        {
            "id": "hook_ghost",
            "type": "subscription.canceled",
            "data": {"id": "sub_ghost", "status": "canceled"},
        },
    )
    assert result is None
