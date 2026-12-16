"""
Tests for the Pagar.me hosted-checkout subscription adoption — PayFlow
Sprint 2 (fechamento).

Scenario: a card subscription starts as a Pagar.me hosted checkout, so
the local OrganizationSubscription is created with
provider_subscription_id NULL. When the customer completes the
checkout, Pagar.me creates the subscription and fires
subscription.created with an id the local record does not know. The
billing service must adopt that id by correlating the event back to
the organization (order_code payflow-sub-org-<id>-<plan> or metadata),
idempotently, and ignore uncorrelated events safely.
"""
from datetime import datetime, timedelta, timezone

import pytest

from app.billing_providers.pagarme_billing_provider import PagarMeBillingProvider
from app.models.billing import BillingProvider as BillingProviderEnum, SubscriptionStatus


class FakePagarMeClient:
    """In-memory stand-in for PagarMeClient (plans + payment links)."""

    def __init__(self):
        self.plans = {}
        self.payment_links = {}
        self._plan_seq = 0
        self._link_seq = 0

    async def create_plan(self, body):
        self._plan_seq += 1
        plan_id = f"plan_fake_{self._plan_seq}"
        self.plans[plan_id] = body
        return {"id": plan_id, **body}

    async def create_payment_link(self, body):
        self._link_seq += 1
        link_id = f"link_fake_{self._link_seq}"
        record = {"id": link_id, "url": f"https://checkout.pagar.me/{link_id}", **body}
        self.payment_links[link_id] = record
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


@pytest.fixture
async def pagarme_service(db_session, pagarme_billing_settings, fake_client):
    from app.services.saas_billing_service import SaaSBillingService

    service = SaaSBillingService(db_session)
    await service.seed_plans()
    return service


@pytest.fixture
async def billing_org(db_session):
    from app.models import User
    from app.models.organization import Organization, OrganizationMember, OrganizationRole

    user = User(
        name="Adoption Owner",
        email="adoption-owner@example.com",
        hashed_password="hashed",
        phone_number="+5511966665555",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    org = Organization(
        name="Adoption Org",
        slug=f"adoption-org-{user.id}",
        owner_user_id=user.id,
        email="contato@adoption.example.com",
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


async def _checkout_subscription(service, org_id, plan_code="pro"):
    """Create the pending local record left by a hosted checkout."""
    sub = await service.create_subscription(
        org_id, plan_code, payment_method="credit_card"
    )
    assert sub.billing_provider == BillingProviderEnum.PAGARME
    assert sub.provider_subscription_id is None
    return sub


def _subscription_created_payload(org_id, provider_sub_id="sub_checkout_1", **data_extra):
    now = datetime.now(timezone.utc)
    data = {
        "id": provider_sub_id,
        "status": "active",
        "current_cycle": {
            "start_at": now.isoformat(),
            "end_at": (now + timedelta(days=30)).isoformat(),
        },
        **data_extra,
    }
    return {"id": "hook_adopt_1", "type": "subscription.created", "data": data}


# ----------------------------------------------------------------------
# Adoption via subscription.created
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_adoption_via_metadata_correlation(pagarme_service, billing_org):
    org_id = billing_org.id
    local = await _checkout_subscription(pagarme_service, org_id)

    payload = _subscription_created_payload(
        org_id,
        metadata={"organization_id": str(org_id), "payflow_plan_code": "pro"},
    )
    result = await pagarme_service.process_billing_webhook("pagarme", payload)

    assert result is not None
    assert result.id == local.id
    assert result.provider_subscription_id == "sub_checkout_1"
    assert result.status == SubscriptionStatus.ACTIVE

    # The binding survives a fresh read and entitlements follow the plan.
    reloaded = await pagarme_service.get_subscription(org_id)
    assert reloaded.provider_subscription_id == "sub_checkout_1"
    entitlements = await pagarme_service.get_entitlements(org_id)
    assert entitlements["plan"] == "pro"

    events = await pagarme_service.get_billing_events(org_id)
    adopted = [e for e in events if e.event_type == "subscription_provider_id_adopted"]
    assert len(adopted) == 1
    assert adopted[0].payload["provider_subscription_id"] == "sub_checkout_1"
    assert adopted[0].payload["source_event_type"] == "subscription.created"


@pytest.mark.asyncio
async def test_adoption_via_order_code_correlation(pagarme_service, billing_org):
    org_id = billing_org.id
    await _checkout_subscription(pagarme_service, org_id)

    payload = _subscription_created_payload(
        org_id, order_code=f"payflow-sub-org-{org_id}-pro"
    )
    result = await pagarme_service.process_billing_webhook("pagarme", payload)

    assert result is not None
    assert result.provider_subscription_id == "sub_checkout_1"
    assert result.status == SubscriptionStatus.ACTIVE

    events = await pagarme_service.get_billing_events(org_id)
    adopted = [e for e in events if e.event_type == "subscription_provider_id_adopted"]
    assert len(adopted) == 1
    assert adopted[0].payload["order_code"] == f"payflow-sub-org-{org_id}-pro"


@pytest.mark.asyncio
async def test_adoption_via_related_charge_paid_event(pagarme_service, billing_org):
    """A charge.paid that lands before subscription.created also adopts."""
    org_id = billing_org.id
    await _checkout_subscription(pagarme_service, org_id)

    payload = {
        "id": "hook_charge_adopt_1",
        "type": "charge.paid",
        "data": {
            "id": "ch_first_cycle",
            "status": "paid",
            "subscription": {
                "id": "sub_checkout_9",
                "metadata": {
                    "organization_id": str(org_id),
                    "payflow_plan_code": "pro",
                },
            },
        },
    }
    result = await pagarme_service.process_billing_webhook("pagarme", payload)

    assert result is not None
    assert result.provider_subscription_id == "sub_checkout_9"
    assert result.status == SubscriptionStatus.ACTIVE


# ----------------------------------------------------------------------
# Idempotency: the same event delivered twice
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_adoption_is_idempotent_on_event_repeat(pagarme_service, billing_org):
    org_id = billing_org.id
    await _checkout_subscription(pagarme_service, org_id)
    payload = _subscription_created_payload(
        org_id, metadata={"organization_id": str(org_id), "payflow_plan_code": "pro"}
    )

    first = await pagarme_service.process_billing_webhook("pagarme", payload)
    second = await pagarme_service.process_billing_webhook("pagarme", payload)

    assert first.provider_subscription_id == "sub_checkout_1"
    assert second.provider_subscription_id == "sub_checkout_1"

    events = await pagarme_service.get_billing_events(org_id)
    webhook_events = [e for e in events if e.provider_event_id == "hook_adopt_1"]
    assert len(webhook_events) == 1
    adopted = [e for e in events if e.event_type == "subscription_provider_id_adopted"]
    assert len(adopted) == 1


# ----------------------------------------------------------------------
# Safety: events that must NOT adopt
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_event_without_correlation_is_ignored(pagarme_service, billing_org):
    org_id = billing_org.id
    local = await _checkout_subscription(pagarme_service, org_id)

    payload = _subscription_created_payload(org_id)  # no metadata, no order_code
    result = await pagarme_service.process_billing_webhook("pagarme", payload)

    assert result is None
    reloaded = await pagarme_service.get_subscription(org_id)
    assert reloaded.id == local.id
    assert reloaded.provider_subscription_id is None


@pytest.mark.asyncio
async def test_adoption_refused_on_plan_mismatch(pagarme_service, billing_org):
    org_id = billing_org.id
    await _checkout_subscription(pagarme_service, org_id, plan_code="pro")

    payload = _subscription_created_payload(
        org_id,
        metadata={"organization_id": str(org_id), "payflow_plan_code": "empresas"},
    )
    result = await pagarme_service.process_billing_webhook("pagarme", payload)

    assert result is None
    reloaded = await pagarme_service.get_subscription(org_id)
    assert reloaded.provider_subscription_id is None


@pytest.mark.asyncio
async def test_adoption_for_unknown_org_is_ignored(pagarme_service, billing_org):
    org_id = billing_org.id
    await _checkout_subscription(pagarme_service, org_id)

    payload = _subscription_created_payload(
        org_id,
        metadata={"organization_id": "999999", "payflow_plan_code": "pro"},
    )
    result = await pagarme_service.process_billing_webhook("pagarme", payload)

    assert result is None
    reloaded = await pagarme_service.get_subscription(org_id)
    assert reloaded.provider_subscription_id is None


# ----------------------------------------------------------------------
# Parser-level correlation extraction
# ----------------------------------------------------------------------

def test_parse_webhook_event_extracts_correlation():
    provider = PagarMeBillingProvider.__new__(PagarMeBillingProvider)

    by_order_code = provider.parse_webhook_event({
        "id": "hook_parse_1",
        "type": "subscription.created",
        "data": {"id": "sub_x", "status": "active", "order_code": "payflow-sub-org-42-pro"},
    })
    assert by_order_code["organization_id"] == 42
    assert by_order_code["plan_code"] == "pro"
    assert by_order_code["order_code"] == "payflow-sub-org-42-pro"

    by_metadata = provider.parse_webhook_event({
        "id": "hook_parse_2",
        "type": "subscription.created",
        "data": {
            "id": "sub_y",
            "status": "active",
            "metadata": {"organization_id": "7", "payflow_plan_code": "essencial"},
        },
    })
    assert by_metadata["organization_id"] == 7
    assert by_metadata["plan_code"] == "essencial"

    uncorrelated = provider.parse_webhook_event({
        "id": "hook_parse_3",
        "type": "subscription.created",
        "data": {"id": "sub_z", "status": "active"},
    })
    assert uncorrelated["organization_id"] is None
    assert uncorrelated["plan_code"] is None
    assert uncorrelated["order_code"] is None
