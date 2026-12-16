"""
Tests for the Pagar.me billing provider — PayFlow Sprint 2 (billing de verdade).
Covers: real organization data as the Pagar.me customer (name/email/
document/phone, owner fallback), card subscriptions via the Pagar.me
hosted checkout (payment link of type "subscription"), the Alembic
migration that adds 'pagarme' to the Postgres billingprovider enum,
and the extended billing-provider contract on the fake provider.
"""
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.billing_providers.pagarme_billing_provider import PagarMeBillingProvider
from app.models.billing import BillingProvider as BillingProviderEnum, SubscriptionStatus


class FakePagarMeClient:
    """In-memory stand-in for PagarMeClient (plans + subscriptions + links)."""

    def __init__(self):
        self.plans = {}
        self.subscriptions = {}
        self.payment_links = {}
        self.create_plan_calls = 0
        self.create_subscription_calls = 0
        self._plan_seq = 0
        self._sub_seq = 0
        self._link_seq = 0

    async def create_plan(self, body):
        self.create_plan_calls += 1
        self._plan_seq += 1
        plan_id = f"plan_fake_{self._plan_seq}"
        self.plans[plan_id] = body
        return {"id": plan_id, **body}

    async def create_subscription(self, body):
        self.create_subscription_calls += 1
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

    async def update_subscription(self, subscription_id, body):
        record = self.subscriptions[subscription_id]
        record.update(body)
        record["status"] = "active"
        return record

    async def cancel_subscription(self, subscription_id, cancel_pending_invoices=True):
        record = self.subscriptions[subscription_id]
        record["status"] = "canceled"
        return record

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


def _make_provider(fake_client):
    provider = PagarMeBillingProvider.__new__(PagarMeBillingProvider)
    provider._client = fake_client
    provider._environment = "test"
    provider._plan_ids = {}
    provider._subscriptions = {}
    return provider


REAL_CUSTOMER_CNPJ = {
    "name": "Padaria do Léo LTDA",
    "email": "financeiro@padariadoleo.com.br",
    "document": "12.345.678/0001-99",
    "phone": "+55 21 96621-2862",
}


# ----------------------------------------------------------------------
# Real organization data as the Pagar.me customer
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_boleto_subscription_uses_real_customer_cnpj(fake_client):
    provider = _make_provider(fake_client)
    result = await provider.create_subscription(
        "pro", organization_id=42, customer=REAL_CUSTOMER_CNPJ
    )
    assert result["payment_method"] == "boleto"

    body = next(iter(fake_client.subscriptions.values()))
    assert body["payment_method"] == "boleto"
    customer = body["customer"]
    assert customer["name"] == "Padaria do Léo LTDA"
    assert customer["email"] == "financeiro@padariadoleo.com.br"
    # Document is normalized to digits and classified as a company (CNPJ).
    assert customer["document"] == "12345678000199"
    assert customer["type"] == "company"
    # BR phone parsed into the Pagar.me phones shape.
    mobile = customer["phones"]["mobile_phone"]
    assert mobile["country_code"] == "55"
    assert mobile["area_code"] == "21"
    assert mobile["number"] == "966212862"


@pytest.mark.asyncio
async def test_boleto_subscription_cpf_customer_is_individual(fake_client):
    provider = _make_provider(fake_client)
    customer = {
        "name": "Léo MEI",
        "email": "leo@example.com",
        "document": "123.456.789-09",
    }
    await provider.create_subscription("essencial", organization_id=7, customer=customer)
    body = next(iter(fake_client.subscriptions.values()))
    assert body["customer"]["document"] == "12345678909"
    assert body["customer"]["type"] == "individual"
    assert "phones" not in body["customer"]


@pytest.mark.asyncio
async def test_customer_without_document_omits_document_fields(fake_client):
    provider = _make_provider(fake_client)
    customer = {"name": "Org Sem Documento", "email": "org@example.com"}
    await provider.create_subscription("pro", organization_id=8, customer=customer)
    body = next(iter(fake_client.subscriptions.values()))
    assert body["customer"] == {"name": "Org Sem Documento", "email": "org@example.com"}


@pytest.mark.asyncio
async def test_no_customer_data_keeps_technical_fallback(fake_client):
    provider = _make_provider(fake_client)
    await provider.create_subscription("pro", organization_id=42)
    body = next(iter(fake_client.subscriptions.values()))
    assert body["customer"] == {
        "name": "PayFlow Organization 42",
        "email": "org-42@payflow.ai",
    }


@pytest.mark.asyncio
async def test_reactivate_reuses_real_customer_and_method(fake_client):
    provider = _make_provider(fake_client)
    created = await provider.create_subscription(
        "pro", organization_id=42, customer=REAL_CUSTOMER_CNPJ
    )
    await provider.cancel_subscription(created["provider_subscription_id"])
    result = await provider.reactivate_subscription(created["provider_subscription_id"])
    assert result["provider_subscription_id"] != created["provider_subscription_id"]
    new_body = fake_client.subscriptions[result["provider_subscription_id"]]
    assert new_body["customer"]["name"] == "Padaria do Léo LTDA"
    assert new_body["customer"]["document"] == "12345678000199"
    assert new_body["payment_method"] == "boleto"


# ----------------------------------------------------------------------
# Card subscription via hosted checkout
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_credit_card_subscription_uses_hosted_checkout(fake_client):
    provider = _make_provider(fake_client)
    result = await provider.create_subscription(
        "pro",
        organization_id=42,
        payment_method="credit_card",
        customer=REAL_CUSTOMER_CNPJ,
    )

    # No direct subscription is created — the checkout produces it later.
    assert fake_client.create_subscription_calls == 0
    assert result["status"] == "pending"
    assert result["payment_method"] == "credit_card"
    assert result["provider_subscription_id"] is None
    assert result["checkout_url"].startswith("https://checkout.pagar.me/")

    link = next(iter(fake_client.payment_links.values()))
    assert link["id"] == result["payment_link_id"]
    assert link["type"] == "subscription"
    # Hosted checkout for recurrence accepts credit card only.
    assert link["payment_settings"]["accepted_payment_methods"] == ["credit_card"]
    # The link is bound to the mirrored Pagar.me plan for "pro".
    assert link["cart_settings"]["recurrences"] == [
        {"plan_id": provider._plan_ids["pro"]}
    ]
    assert link["order_code"] == "payflow-sub-org-42-pro"


@pytest.mark.asyncio
async def test_unsupported_payment_method_raises(fake_client):
    provider = _make_provider(fake_client)
    with pytest.raises(ValueError, match="Unsupported payment method"):
        await provider.create_subscription(
            "pro", organization_id=1, payment_method="pix"
        )


# ----------------------------------------------------------------------
# Extended contract on the fake provider
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fake_provider_accepts_extended_contract():
    from app.billing_providers.fake_billing_provider import FakeBillingProvider

    provider = FakeBillingProvider()
    result = await provider.create_subscription(
        "pro",
        organization_id=1,
        payment_method="credit_card",
        customer={"name": "Org", "email": "org@example.com"},
    )
    assert result["status"] == "active"
    assert result["payment_method"] == "credit_card"


# ----------------------------------------------------------------------
# Service integration: the service feeds real org data to the provider
# ----------------------------------------------------------------------

@pytest.fixture
async def pagarme_service(db_session, pagarme_billing_settings, fake_client):
    from app.services.saas_billing_service import SaaSBillingService

    service = SaaSBillingService(db_session)
    await service.seed_plans()
    return service


async def _make_org(db_session, *, with_org_contact=True):
    from app.models import User
    from app.models.organization import Organization, OrganizationMember, OrganizationRole

    user = User(
        name="Org Owner",
        email="owner@example.com",
        hashed_password="hashed",
        phone_number="+5511988887777",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    org = Organization(
        name="Transportadora Real LTDA",
        slug=f"transportadora-real-{user.id}",
        owner_user_id=user.id,
        document="98.765.432/0001-10" if with_org_contact else None,
        email="contato@transportadorareal.com.br" if with_org_contact else None,
        phone="+55 11 4002-8922" if with_org_contact else None,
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
async def test_service_passes_real_org_data_to_provider(
    pagarme_service, fake_client, db_session
):
    org = await _make_org(db_session, with_org_contact=True)
    sub = await pagarme_service.create_subscription(org.id, "pro")
    assert sub.billing_provider == BillingProviderEnum.PAGARME

    body = next(iter(fake_client.subscriptions.values()))
    customer = body["customer"]
    assert customer["name"] == "Transportadora Real LTDA"
    assert customer["email"] == "contato@transportadorareal.com.br"
    assert customer["document"] == "98765432000110"
    assert customer["type"] == "company"
    assert customer["phones"]["mobile_phone"]["area_code"] == "11"


@pytest.mark.asyncio
async def test_service_falls_back_to_owner_contact(
    pagarme_service, fake_client, db_session
):
    org = await _make_org(db_session, with_org_contact=False)
    await pagarme_service.create_subscription(org.id, "essencial")

    body = next(iter(fake_client.subscriptions.values()))
    customer = body["customer"]
    assert customer["name"] == "Transportadora Real LTDA"
    # Org has no email/phone of its own — the owner's are used.
    assert customer["email"] == "owner@example.com"
    assert customer["phones"]["mobile_phone"]["area_code"] == "11"
    assert "document" not in customer


@pytest.mark.asyncio
async def test_service_credit_card_checkout_flow(
    pagarme_service, fake_client, db_session
):
    org = await _make_org(db_session, with_org_contact=True)
    sub = await pagarme_service.create_subscription(
        org.id, "pro", payment_method="credit_card"
    )
    assert sub.billing_provider == BillingProviderEnum.PAGARME
    # Checkout pending: no provider subscription exists yet.
    assert sub.provider_subscription_id is None
    assert fake_client.create_subscription_calls == 0

    events = await pagarme_service.get_billing_events(org.id)
    created = [e for e in events if e.event_type == "subscription_created"]
    assert len(created) == 1
    assert created[0].payload["checkout_url"].startswith("https://checkout.pagar.me/")
    assert created[0].payload["payment_method"] == "credit_card"
    assert created[0].payload["status"] == "pending"


# ----------------------------------------------------------------------
# Alembic migration: 'pagarme' value on the Postgres billingprovider enum
# ----------------------------------------------------------------------

def _load_migration_module():
    versions = Path(__file__).resolve().parents[1] / "migrations" / "versions"
    path = versions / "o4d5e6f7g8h9_add_pagarme_billing_provider_enum.py"
    spec = importlib.util.spec_from_file_location("migration_o4d5e6f7g8h9", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_revision_chain_and_single_head():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    module = _load_migration_module()
    assert module.revision == "o4d5e6f7g8h9"
    assert module.down_revision == "n3c4d5e6f7g8"

    cfg = Config()
    migrations_dir = Path(__file__).resolve().parents[1] / "migrations"
    cfg.set_main_option("script_location", str(migrations_dir))
    script = ScriptDirectory.from_config(cfg)
    assert script.get_heads() == ["o4d5e6f7g8h9"]


def test_migration_upgrade_is_noop_on_sqlite():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine

    module = _load_migration_module()
    engine = create_engine("sqlite://")
    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            module.upgrade()  # must not raise on non-Postgres dialects
            module.downgrade()
