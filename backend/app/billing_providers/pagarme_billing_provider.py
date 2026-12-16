"""
Pagar.me billing provider — PayFlow Sprint 0.2.

Implements the SaaS billing contract (BaseBillingProvider) on top of the
Pagar.me Core API v5 recurrence: plans + subscriptions.

Design notes:
- Local plan codes (free/essencial/pro/empresas) are mirrored to Pagar.me
  plans on demand (POST /plans) using the approved ladder prices from
  SaaSBillingService.PLAN_DEFINITIONS; the Pagar.me plan id is cached.
- Sprint 2: the service passes the REAL organization data (name, email,
  document, phone) and the Pagar.me customer is built from it. The old
  technical customer (org-<id>@payflow.ai) remains only as a fallback
  for direct calls that carry no customer data.
- Payment methods: "boleto" creates the subscription directly via the
  API (customer inline). "credit_card" goes through the Pagar.me hosted
  checkout (POST /paymentlinks with type "subscription" + the mirrored
  plan id): the customer enters the card on Pagar.me's page, raw card
  data never touches PayFlow, and Pagar.me creates the subscription
  when the checkout completes (its subscription.created / charge.paid
  webhooks then reconcile the local record).
- Pagar.me cannot un-cancel a subscription: reactivation creates a fresh
  subscription for the same organization/plan (cancel-and-recreate),
  reusing the customer data and payment method of the original one.

Security:
- Never logs the secret key; webhook payloads are sanitized before storage.
"""
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from app.billing_providers.base import BaseBillingProvider
from app.core.config import settings
from app.core.logging import logger


_PAGARME_SUBSCRIPTION_STATUS_MAP = {
    "active": "active",
    "trial": "active",
    "pending": "active",
    "pending_payment": "active",
    "canceled": "cancelled",
    "cancelled": "cancelled",
    "suspended": "past_due",
    "ended": "expired",
    "expired": "expired",
    "deleted": "cancelled",
}


def _to_cents(value: Any) -> int:
    from decimal import Decimal, ROUND_HALF_UP
    return int((Decimal(str(value)) * 100).to_integral_value(rounding=ROUND_HALF_UP))


class PagarMeBillingProvider(BaseBillingProvider):
    """Billing provider backed by Pagar.me recurrence (API v5)."""

    def __init__(self):
        from app.integrations.pagarme_client import PagarMeClient

        if settings.ENABLE_DEMO_MODE:
            raise RuntimeError(
                "Demo mode is active. Pagar.me billing provider cannot be used in demo mode. "
                "Set ENABLE_DEMO_MODE=false or use PAYFLOW_BILLING_PROVIDER=fake."
            )
        if not settings.PAGARME_SECRET_KEY:
            raise RuntimeError(
                "Pagar.me billing provider requires PAGARME_SECRET_KEY. "
                "Configure PAGARME_SECRET_KEY or set PAYFLOW_BILLING_PROVIDER=fake."
            )

        self._client = PagarMeClient()
        self._environment = settings.PAGARME_ENVIRONMENT
        self._plan_ids: Dict[str, str] = {}
        # subscription_id -> {"organization_id": int, "plan_code": str}
        self._subscriptions: Dict[str, Dict[str, Any]] = {}

    @property
    def name(self) -> str:
        return "pagarme"

    # ------------------------------------------------------------------
    # Plan mirroring
    # ------------------------------------------------------------------

    async def _ensure_plan(self, plan_code: str) -> str:
        """Return the Pagar.me plan id for a local plan code, creating it once."""
        if plan_code in self._plan_ids:
            return self._plan_ids[plan_code]

        from app.services.saas_billing_service import PLAN_DEFINITIONS

        plan_def = next((p for p in PLAN_DEFINITIONS if p["code"] == plan_code), None)
        if plan_def is None:
            raise ValueError(f"Unknown local plan code '{plan_code}'")

        body = {
            "name": f"PayFlow {plan_def['name']}",
            "description": plan_def.get("description") or f"Plano {plan_def['name']} do PayFlow",
            "interval": "month",
            "interval_count": 1,
            "billing_type": "prepaid",
            "items": [
                {
                    "name": f"Assinatura {plan_def['name']}",
                    "description": plan_def.get("description") or "Assinatura mensal PayFlow",
                    "quantity": 1,
                    "pricing_scheme": {"price": _to_cents(plan_def["price_monthly"])},
                }
            ],
            "metadata": {"payflow_plan_code": plan_code},
        }
        plan = await self._client.create_plan(body)
        plan_id = plan.get("id")
        if not plan_id:
            raise RuntimeError("Pagar.me API returned plan without id")
        self._plan_ids[plan_code] = plan_id
        logger.info(f"Pagar.me billing: mirrored plan {plan_code} -> {plan_id}")
        return plan_id

    # ------------------------------------------------------------------
    # Customer building (Sprint 2: real organization data)
    # ------------------------------------------------------------------

    def _build_customer(
        self,
        customer: Optional[Dict[str, Any]],
        organization_id: int,
    ) -> Dict[str, Any]:
        """Build the Pagar.me customer payload from real organization data.

        Falls back to the legacy technical customer only when no real
        data was provided at all (direct calls outside the service).
        """
        if not customer or not customer.get("name"):
            return {
                "name": f"PayFlow Organization {organization_id}",
                "email": f"org-{organization_id}@payflow.ai",
            }

        payload: Dict[str, Any] = {"name": customer["name"]}
        if customer.get("email"):
            payload["email"] = customer["email"]

        document = "".join(
            ch for ch in str(customer.get("document") or "") if ch.isdigit()
        )
        if len(document) == 14:
            payload["document"] = document
            payload["type"] = "company"
        elif len(document) == 11:
            payload["document"] = document
            payload["type"] = "individual"

        phone = customer.get("phone")
        if phone:
            from app.providers.pagarme_provider import _parse_br_phone

            phones = _parse_br_phone(phone)
            if phones:
                payload["phones"] = phones
        return payload

    # ------------------------------------------------------------------
    # BaseBillingProvider contract
    # ------------------------------------------------------------------

    async def create_subscription(
        self,
        plan_code: str,
        organization_id: int,
        payment_method: str = "boleto",
        customer: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        method = (payment_method or "boleto").lower()
        if method in ("credit_card", "card"):
            return await self._create_checkout_subscription(
                plan_code, organization_id, customer
            )
        if method != "boleto":
            raise ValueError(f"Unsupported payment method '{payment_method}'")

        from app.integrations.pagarme_client import PagarMeApiError

        plan_id = await self._ensure_plan(plan_code)
        body = {
            "plan_id": plan_id,
            "payment_method": "boleto",
            "boleto_due_days": 5,
            "customer": self._build_customer(customer, organization_id),
            "metadata": {
                "organization_id": str(organization_id),
                "payflow_plan_code": plan_code,
            },
        }
        try:
            subscription = await self._client.create_subscription(body)
        except PagarMeApiError as e:
            logger.error(f"Pagar.me create_subscription failed: {e.status_code} — {e}")
            raise RuntimeError(f"Pagar.me API error: {e}") from e

        subscription_id = subscription.get("id")
        if not subscription_id:
            raise RuntimeError("Pagar.me API returned subscription without id")

        self._subscriptions[subscription_id] = {
            "organization_id": organization_id,
            "plan_code": plan_code,
            "payment_method": "boleto",
            "customer": customer,
        }
        result = self._normalize_subscription(subscription)
        result["payment_method"] = "boleto"
        return result

    async def _create_checkout_subscription(
        self,
        plan_code: str,
        organization_id: int,
        customer: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Card subscription via Pagar.me hosted checkout (payment link).

        Creates a payment link of type "subscription" bound to the
        mirrored plan. The customer registers the card on Pagar.me's
        hosted page — raw card data never touches PayFlow — and
        Pagar.me creates the subscription when the checkout completes.
        No provider subscription exists yet, so the result carries the
        checkout URL with status "pending" and no subscription id.
        """
        from app.integrations.pagarme_client import PagarMeApiError
        from app.services.saas_billing_service import PLAN_DEFINITIONS

        plan_id = await self._ensure_plan(plan_code)
        plan_def = next(p for p in PLAN_DEFINITIONS if p["code"] == plan_code)
        body: Dict[str, Any] = {
            "type": "subscription",
            "name": f"Assinatura PayFlow {plan_def['name']}",
            "payment_settings": {"accepted_payment_methods": ["credit_card"]},
            "cart_settings": {"recurrences": [{"plan_id": plan_id}]},
            # Correlation id stamped on everything the link produces.
            "order_code": f"payflow-sub-org-{organization_id}-{plan_code}",
        }
        try:
            link = await self._client.create_payment_link(body)
        except PagarMeApiError as e:
            logger.error(f"Pagar.me subscription checkout failed: {e.status_code} — {e}")
            raise RuntimeError(f"Pagar.me API error: {e}") from e

        link_id = link.get("id")
        checkout_url = link.get("url")
        if not link_id or not checkout_url:
            raise RuntimeError("Pagar.me API returned payment link without id/url")

        logger.info(
            f"Pagar.me billing: subscription checkout {link_id} created "
            f"for org {organization_id} plan {plan_code}"
        )
        now = datetime.now(timezone.utc).isoformat()
        return {
            "provider_subscription_id": None,
            "status": "pending",
            "payment_method": "credit_card",
            "checkout_url": checkout_url,
            "payment_link_id": link_id,
            "current_period_start": now,
            "current_period_end": None,
            "trial_ends_at": None,
        }

    async def cancel_subscription(
        self, provider_subscription_id: str
    ) -> Dict[str, Any]:
        from app.integrations.pagarme_client import PagarMeApiError

        try:
            await self._client.cancel_subscription(provider_subscription_id)
        except PagarMeApiError as e:
            logger.error(f"Pagar.me cancel_subscription failed: {e.status_code} — {e}")
            raise RuntimeError(f"Pagar.me API error: {e}") from e

        # Pagar.me cancels immediately; there is no cancel-at-period-end mode.
        return {
            "status": "cancelled",
            "cancel_at_period_end": False,
        }

    async def change_plan(
        self, provider_subscription_id: str, new_plan_code: str
    ) -> Dict[str, Any]:
        from app.integrations.pagarme_client import PagarMeApiError

        new_plan_id = await self._ensure_plan(new_plan_code)
        try:
            subscription = await self._client.update_subscription(
                provider_subscription_id, {"plan_id": new_plan_id}
            )
        except PagarMeApiError as e:
            logger.error(f"Pagar.me change_plan failed: {e.status_code} — {e}")
            raise RuntimeError(f"Pagar.me API error: {e}") from e

        if provider_subscription_id in self._subscriptions:
            self._subscriptions[provider_subscription_id]["plan_code"] = new_plan_code

        result = self._normalize_subscription(subscription)
        result["plan_code"] = new_plan_code
        return result

    async def reactivate_subscription(
        self, provider_subscription_id: str
    ) -> Dict[str, Any]:
        """Reactivate by recreating the subscription (Pagar.me has no un-cancel)."""
        record = self._subscriptions.get(provider_subscription_id)
        if not record:
            raise RuntimeError(
                f"Cannot reactivate unknown Pagar.me subscription {provider_subscription_id}: "
                "organization/plan mapping not found. Create a new subscription instead."
            )
        result = await self.create_subscription(
            record["plan_code"],
            record["organization_id"],
            payment_method=record.get("payment_method", "boleto"),
            customer=record.get("customer"),
        )
        result["cancel_at_period_end"] = False
        return result

    # ------------------------------------------------------------------
    # Webhooks
    # ------------------------------------------------------------------

    def parse_webhook_event(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Normalize a Pagar.me billing webhook into a billing event.

        Handles subscription.* events (data = subscription) and the
        charge/invoice events of a recurrence cycle (data carries the
        subscription reference).
        """
        event_type = str(payload.get("type", "")).lower()
        data = payload.get("data") or {}
        if not isinstance(data, dict):
            return None

        subscription_id: Optional[str] = None
        if event_type.startswith("subscription."):
            subscription_id = data.get("id")
        else:
            subscription_id = data.get("subscription_id")
            subscription_obj = data.get("subscription")
            if not subscription_id and isinstance(subscription_obj, dict):
                subscription_id = subscription_obj.get("id")

        if not subscription_id:
            logger.warning(f"Pagar.me billing webhook without subscription id: type={event_type}")
            return None

        provider_status = data.get("status")
        status = None
        if provider_status:
            status = _PAGARME_SUBSCRIPTION_STATUS_MAP.get(str(provider_status).lower())

        cycle = data.get("current_cycle") or {}
        return {
            "event_type": event_type or "unknown",
            "provider_subscription_id": subscription_id,
            "provider_event_id": payload.get("id"),
            "status": status,
            "current_period_start": cycle.get("start_at"),
            "current_period_end": cycle.get("end_at"),
            "raw_data": _sanitize_webhook_payload(payload),
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _normalize_subscription(self, subscription: Dict[str, Any]) -> Dict[str, Any]:
        provider_status = str(subscription.get("status", "active")).lower()
        status = _PAGARME_SUBSCRIPTION_STATUS_MAP.get(provider_status, "active")
        cycle = subscription.get("current_cycle") or {}
        now = datetime.now(timezone.utc).isoformat()
        return {
            "provider_subscription_id": subscription.get("id"),
            "status": status,
            "current_period_start": cycle.get("start_at") or now,
            "current_period_end": cycle.get("end_at"),
            "trial_ends_at": subscription.get("trial_ends_at"),
        }


def _sanitize_webhook_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Sanitize webhook payload before storage — remove sensitive keys."""
    from app.integrations.pagarme_client import _sanitize_for_log
    return _sanitize_for_log(payload)
