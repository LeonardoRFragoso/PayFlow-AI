"""
Pagar.me payment provider — PayFlow Sprint 0 (house default gateway).

Implements the PaymentProvider interface on the Pagar.me Core API v5:
- Pix and boleto charges are created as orders with a single payment; the
  provider charge id is the Pagar.me charge id (ch_...) so charge.* webhooks
  reconcile directly.
- Credit card charges go through the Pagar.me hosted checkout (payment link):
  raw card data never touches PayFlow (PCI scope stays with Pagar.me). The
  payer completes the card payment on Pagar.me's page and the resulting
  order/charge webhooks reconcile the charge.
- Webhooks are authenticated with the Basic Auth credentials configured on
  the webhook in the Pagar.me dashboard (Pagar.me does not sign payloads).

Security:
- Never logs the secret key.
- Sanitizes raw responses before logging/storage.
- Returns only normalized data to ChargeService.
"""
import logging
import random
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, Optional

from app.providers.base import PaymentProvider
from app.core.config import settings

logger = logging.getLogger(__name__)

_PAGARME_STATUS_MAP = {
    "paid": "paid",
    "overpaid": "paid",
    "settled": "paid",
    "pending": "pending",
    "processing": "pending",
    "antifraud_pending": "pending",
    "canceled": "cancelled",
    "aborted": "cancelled",
    "refunded": "cancelled",
}

_BILLING_TYPE_MAP = {
    "pix": "pix",
    "boleto": "boleto",
    "credit_card": "credit_card",
    "card": "credit_card",
    "checkout": "credit_card",
    "undefined": "credit_card",
}


def _to_cents(amount: Decimal) -> int:
    """Convert a BRL Decimal amount to integer centavos (API v5 contract)."""
    return int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP))


def _from_cents(cents: Any) -> Optional[Decimal]:
    if cents is None:
        return None
    try:
        return Decimal(str(cents)) / Decimal("100")
    except Exception:
        return None


def _generate_test_cpf() -> str:
    """Generate a valid-format CPF for test mode only (mirrors Asaas sandbox)."""
    digits = [random.randint(0, 9) for _ in range(9)]
    s1 = sum(d * (10 - i) for i, d in enumerate(digits)) % 11
    s1 = 0 if s1 < 2 else 11 - s1
    digits.append(s1)
    s2 = sum(d * (11 - i) for i, d in enumerate(digits)) % 11
    s2 = 0 if s2 < 2 else 11 - s2
    digits.append(s2)
    return "".join(str(d) for d in digits)


def _parse_br_phone(phone: Optional[str]) -> Optional[Dict[str, Any]]:
    """Parse a Brazilian phone into the Pagar.me phones shape."""
    if not phone:
        return None
    digits = "".join(ch for ch in phone if ch.isdigit())
    if digits.startswith("55") and len(digits) >= 12:
        country_code, area_code, number = "55", digits[2:4], digits[4:]
    elif len(digits) in (10, 11):
        country_code, area_code, number = "55", digits[:2], digits[2:]
    else:
        return None
    return {
        "mobile_phone": {
            "country_code": country_code,
            "area_code": area_code,
            "number": number,
        }
    }


class PagarMePaymentProvider(PaymentProvider):
    """Pagar.me charge provider (Pix, boleto, card via hosted checkout)."""

    name = "pagarme"

    def __init__(self):
        from app.integrations.pagarme_client import PagarMeClient

        if not settings.ENABLE_PAGARME_CHARGE_PROVIDER:
            raise RuntimeError(
                "Pagar.me charge provider is not enabled. "
                "Set ENABLE_PAGARME_CHARGE_PROVIDER=true to use it."
            )
        if settings.ENABLE_DEMO_MODE:
            raise RuntimeError(
                "Demo mode is active. Pagar.me provider cannot be used in demo mode. "
                "Set ENABLE_DEMO_MODE=false or use PAYFLOW_PAYMENT_PROVIDER=fake."
            )
        if not settings.PAGARME_SECRET_KEY:
            raise RuntimeError(
                "ENABLE_PAGARME_CHARGE_PROVIDER=true but PAGARME_SECRET_KEY is not set. "
                "Configure PAGARME_SECRET_KEY or set ENABLE_PAGARME_CHARGE_PROVIDER=false."
            )

        self._client = PagarMeClient()
        self._environment = settings.PAGARME_ENVIRONMENT
        self._test_mode = (
            self._environment == "test"
            or (settings.PAGARME_SECRET_KEY or "").startswith("sk_test_")
        )

    # ------------------------------------------------------------------
    # Charge creation
    # ------------------------------------------------------------------

    def _build_customer(
        self,
        customer_name: str,
        customer_phone: Optional[str],
        payer_email: Optional[str],
    ) -> Dict[str, Any]:
        customer: Dict[str, Any] = {"name": customer_name}
        if payer_email:
            customer["email"] = payer_email
        phones = _parse_br_phone(customer_phone)
        if phones:
            customer["phones"] = phones
        if self._test_mode:
            # Test mode only: Pagar.me requires a customer document for
            # Pix/boleto orders. Mirrors the Asaas sandbox CPF approach —
            # never used with live keys.
            customer["document"] = _generate_test_cpf()
            customer["type"] = "individual"
        return customer

    async def create_charge(
        self,
        amount: Decimal,
        description: str,
        customer_name: str,
        customer_phone: Optional[str] = None,
        external_reference: Optional[str] = None,
        due_date: Optional[str] = None,
        payer_email: Optional[str] = None,
        billing_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        from app.integrations.pagarme_client import PagarMeApiError

        method = _BILLING_TYPE_MAP.get((billing_type or "pix").lower(), "pix")
        amount_cents = _to_cents(amount)

        try:
            if method == "credit_card":
                return await self._create_checkout_charge(
                    amount_cents=amount_cents,
                    description=description,
                    external_reference=external_reference,
                )
            return await self._create_order_charge(
                amount_cents=amount_cents,
                amount=amount,
                description=description,
                customer_name=customer_name,
                customer_phone=customer_phone,
                external_reference=external_reference,
                due_date=due_date,
                payer_email=payer_email,
                method=method,
            )
        except PagarMeApiError as e:
            logger.error(f"Pagar.me create_charge failed: {e.status_code} — {e}")
            raise RuntimeError(f"Pagar.me API error: {e}") from e

    async def _create_order_charge(
        self,
        amount_cents: int,
        amount: Decimal,
        description: str,
        customer_name: str,
        customer_phone: Optional[str],
        external_reference: Optional[str],
        due_date: Optional[str],
        payer_email: Optional[str],
        method: str,
    ) -> Dict[str, Any]:
        if method == "pix":
            payment: Dict[str, Any] = {
                "payment_method": "pix",
                "pix": {"expires_in": settings.PAGARME_PIX_EXPIRES_IN},
            }
        else:  # boleto
            boleto: Dict[str, Any] = {}
            if due_date:
                boleto["due_at"] = due_date
            payment = {"payment_method": "boleto", "boleto": boleto}

        body: Dict[str, Any] = {
            "items": [
                {
                    "amount": amount_cents,
                    "description": (description or "Cobrança PayFlow")[:120],
                    "quantity": 1,
                }
            ],
            "customer": self._build_customer(customer_name, customer_phone, payer_email),
            "payments": [payment],
            "closed": True,
        }
        if external_reference:
            # The order code is echoed back on every charge of the order,
            # which is how webhooks recover our external reference.
            body["code"] = external_reference
            body["metadata"] = {"external_reference": external_reference}

        order = await self._client.create_order(body)

        charges = order.get("charges") or []
        charge = charges[0] if charges else {}
        charge_id = charge.get("id")
        if not charge_id:
            logger.error(f"Pagar.me create_order returned no charge id: {order.get('id')}")
            raise RuntimeError("Pagar.me API returned order without charge id")

        last_tx = charge.get("last_transaction") or {}
        provider_status = charge.get("status", "pending")

        qr_code = None
        qr_code_base64 = None
        payment_link = None
        bank_slip_url = None
        if method == "pix":
            qr_code = last_tx.get("qr_code")
            payment_link = last_tx.get("qr_code_url")
        else:
            bank_slip_url = last_tx.get("url")
            payment_link = bank_slip_url

        return {
            "provider_charge_id": charge_id,
            "payment_link": payment_link,
            "qr_code": qr_code,
            "qr_code_base64": qr_code_base64,
            "provider_bank_slip_url": bank_slip_url,
            "provider_status": provider_status,
            "status": _PAGARME_STATUS_MAP.get(provider_status, "pending"),
            "amount": float(amount),
            "raw_response": {
                "order_id": order.get("id"),
                "charge_id": charge_id,
                "payment_method": method,
                "status": provider_status,
                "qr_code_url": last_tx.get("qr_code_url"),
                "boleto_url": bank_slip_url,
                "boleto_line": last_tx.get("line"),
                "environment": self._environment,
            },
        }

    async def _create_checkout_charge(
        self,
        amount_cents: int,
        description: str,
        external_reference: Optional[str],
    ) -> Dict[str, Any]:
        """Card charge via Pagar.me hosted checkout (payment link).

        Raw card data never reaches PayFlow; the payer pays on Pagar.me's
        hosted page and the resulting order/charge webhooks reconcile it.
        """
        body: Dict[str, Any] = {
            "type": "order",
            "payment_settings": {"accepted_payment_methods": ["credit_card"]},
            "cart_settings": {
                "items": [
                    {
                        "name": (description or "Cobrança PayFlow")[:120],
                        "amount": amount_cents,
                        "default_quantity": 1,
                    }
                ]
            },
        }
        if external_reference:
            body["order_code"] = external_reference

        link = await self._client.create_payment_link(body)
        link_id = link.get("id")
        if not link_id:
            logger.error("Pagar.me create_payment_link returned no id")
            raise RuntimeError("Pagar.me API returned payment link without id")

        return {
            "provider_charge_id": link_id,
            "payment_link": link.get("url"),
            "qr_code": None,
            "qr_code_base64": None,
            "provider_bank_slip_url": None,
            "provider_status": "pending",
            "status": "pending",
            "amount": amount_cents / 100.0,
            "raw_response": {
                "payment_link_id": link_id,
                "payment_method": "credit_card",
                "checkout": True,
                "status": "pending",
                "environment": self._environment,
            },
        }

    # ------------------------------------------------------------------
    # Charge lookup / cancellation
    # ------------------------------------------------------------------

    async def get_charge(self, provider_charge_id: str) -> Optional[Dict[str, Any]]:
        from app.integrations.pagarme_client import PagarMeApiError

        try:
            charge = await self._client.get_charge(provider_charge_id)
            provider_status = charge.get("status", "pending")
            return {
                "provider_charge_id": charge["id"],
                "status": _PAGARME_STATUS_MAP.get(provider_status, "pending"),
                "provider_status": provider_status,
                "amount": _from_cents(charge.get("amount")),
                "raw_response": {
                    "id": charge["id"],
                    "status": provider_status,
                    "amount": charge.get("amount"),
                },
            }
        except PagarMeApiError as e:
            if e.status_code == 404:
                return None
            logger.error(f"Pagar.me get_charge failed: {e}")
            raise RuntimeError(f"Pagar.me API error: {e}") from e

    async def cancel_charge(self, provider_charge_id: str) -> bool:
        from app.integrations.pagarme_client import PagarMeApiError

        try:
            await self._client.cancel_charge(provider_charge_id)
            return True
        except PagarMeApiError as e:
            logger.error(f"Pagar.me cancel_charge failed: {e}")
            return False

    # ------------------------------------------------------------------
    # Webhooks
    # ------------------------------------------------------------------

    def validate_webhook(self, headers: Dict[str, Any], payload: Dict[str, Any]) -> bool:
        """Validate the Basic Auth credentials Pagar.me sends with webhooks.

        The credentials are the ones configured on the webhook in the
        Pagar.me dashboard. When they are not configured locally, every
        webhook is rejected (same hardening posture as the Asaas token).
        """
        import base64
        import hmac

        user = settings.PAGARME_WEBHOOK_USER
        password = settings.PAGARME_WEBHOOK_PASSWORD
        if not user or not password:
            logger.warning("PAGARME_WEBHOOK_USER/PASSWORD not configured — rejecting webhook")
            return False

        auth = headers.get("authorization") or headers.get("Authorization")
        if not auth or not auth.startswith("Basic "):
            logger.warning("Pagar.me webhook without Basic Authorization header")
            return False

        try:
            decoded = base64.b64decode(auth[len("Basic "):]).decode("utf-8")
        except Exception:
            logger.warning("Pagar.me webhook with malformed Authorization header")
            return False

        expected = f"{user}:{password}"
        return hmac.compare_digest(decoded, expected)

    def parse_webhook_event(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        event_type = str(payload.get("type", "")).lower()
        data = payload.get("data") or {}
        if not isinstance(data, dict):
            logger.warning(f"Pagar.me webhook with non-object data: type={event_type}")
            return None

        provider_charge_id: Optional[str] = None
        provider_status: Optional[str] = None
        amount_cents: Any = None

        if event_type.startswith("charge."):
            provider_charge_id = data.get("id")
            provider_status = data.get("status")
            amount_cents = data.get("amount")
        elif event_type.startswith("order."):
            charges = data.get("charges") or []
            first_charge = charges[0] if charges and isinstance(charges[0], dict) else {}
            provider_charge_id = first_charge.get("id") or data.get("id")
            provider_status = data.get("status")
            amount_cents = data.get("amount", first_charge.get("amount"))
        else:
            logger.warning(f"Pagar.me webhook with unsupported event type: {event_type}")
            return None

        if not provider_charge_id:
            logger.warning(f"Pagar.me webhook without charge/order id: type={event_type}")
            return None

        status: Optional[str] = None
        if provider_status:
            status = _PAGARME_STATUS_MAP.get(str(provider_status).lower())
        if event_type in ("charge.payment_failed", "order.payment_failed"):
            status = None

        metadata = data.get("metadata") or {}
        external_reference = (
            metadata.get("external_reference")
            or data.get("code")
        )

        paid_at = None
        if status == "paid":
            paid_at = data.get("paid_at") or datetime.now(timezone.utc).isoformat()

        return {
            "event_type": event_type or "unknown",
            "provider_charge_id": provider_charge_id,
            "external_reference": external_reference,
            "amount": _from_cents(amount_cents),
            "status": status,
            "paid_at": paid_at,
            "raw_data": _sanitize_webhook_payload(payload),
        }


def _sanitize_webhook_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Sanitize webhook payload before storage — remove sensitive keys."""
    from app.integrations.pagarme_client import _sanitize_for_log
    return _sanitize_for_log(payload)
