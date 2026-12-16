"""
Pagar.me HTTP client — PayFlow Sprint 0 (Pagar.me as house gateway).

Handles all HTTP communication with the Pagar.me Core API v5.
- Authentication: HTTP Basic with the secret key as username and an empty
  password (sk_test_... = test mode, sk_live_... = production; same host).
- All monetary amounts are integer centavos, per the API contract.
- Never logs the secret key or sensitive headers.
- Timeout on all requests; retries on 5xx and timeouts only (safe retries).
- Sanitizes response data before logging.
"""
import asyncio
import base64
import logging
from typing import Any, Dict, Optional

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

_TIMEOUT = 30.0
_MAX_RETRIES = 2
_RETRY_DELAY = 1.0

_SENSITIVE_KEYS = {
    "access_token", "api_key", "apikey", "token", "secret",
    "password", "authorization", "credential", "client_secret",
    "number", "cvv", "card_number", "card_cvv",
}


class PagarMeApiError(Exception):
    """Raised when the Pagar.me API returns an error."""

    def __init__(self, message: str, status_code: int = 0, detail: Optional[dict] = None):
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail


def _sanitize_for_log(data: Any) -> Any:
    """Remove sensitive values from data before logging."""
    if isinstance(data, dict):
        return {
            k: ("[REDACTED]" if k.lower() in _SENSITIVE_KEYS else _sanitize_for_log(v))
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [_sanitize_for_log(item) for item in data]
    return data


class PagarMeClient:
    """HTTP client for the Pagar.me Core API v5 (test/production)."""

    def __init__(
        self,
        secret_key: Optional[str] = None,
        base_url: Optional[str] = None,
    ):
        self._secret_key = secret_key or settings.PAGARME_SECRET_KEY
        self._base_url = (base_url or settings.PAGARME_API_BASE_URL).rstrip("/")
        self._environment = settings.PAGARME_ENVIRONMENT

        if not self._secret_key:
            raise PagarMeApiError(
                "PAGARME_SECRET_KEY is not configured. "
                "Set ENABLE_PAGARME_CHARGE_PROVIDER=false or provide a valid secret key.",
                status_code=401,
            )

        if settings.ENVIRONMENT == "production" and self._secret_key.startswith("sk_test_"):
            raise PagarMeApiError(
                "Pagar.me test key (sk_test_) detected in production environment. "
                "Configure a live secret key (sk_live_) for production.",
                status_code=500,
            )

    @property
    def _headers(self) -> Dict[str, str]:
        token = base64.b64encode(f"{self._secret_key}:".encode("utf-8")).decode("ascii")
        return {
            "Authorization": f"Basic {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _request(
        self,
        method: str,
        path: str,
        json: Optional[dict] = None,
        params: Optional[dict] = None,
    ) -> Dict[str, Any]:
        url = f"{self._base_url}{path}"
        last_exc: Optional[Exception] = None

        for attempt in range(_MAX_RETRIES + 1):
            try:
                async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                    resp = await client.request(
                        method=method,
                        url=url,
                        json=json,
                        params=params,
                        headers=self._headers,
                    )

                    if resp.status_code >= 500:
                        body = resp.text[:500] if resp.text else ""
                        logger.warning(
                            f"Pagar.me API {method} {path} returned {resp.status_code}, "
                            f"attempt {attempt + 1}/{_MAX_RETRIES + 1}"
                        )
                        last_exc = PagarMeApiError(
                            f"Pagar.me API error {resp.status_code}: {body}",
                            status_code=resp.status_code,
                        )
                        if attempt < _MAX_RETRIES:
                            await asyncio.sleep(_RETRY_DELAY * (attempt + 1))
                            continue
                        raise last_exc

                    if resp.status_code >= 400:
                        detail = None
                        try:
                            detail = resp.json()
                        except Exception:
                            pass
                        sanitized = _sanitize_for_log(detail)
                        logger.error(
                            f"Pagar.me API {method} {path} returned {resp.status_code}: {sanitized}"
                        )
                        raise PagarMeApiError(
                            f"Pagar.me API error {resp.status_code}",
                            status_code=resp.status_code,
                            detail=detail,
                        )

                    if resp.status_code == 204 or not resp.content:
                        return {}

                    try:
                        return resp.json()
                    except Exception as json_err:
                        logger.error(
                            f"Pagar.me API {method} {path} returned invalid JSON: {json_err}"
                        )
                        raise PagarMeApiError(
                            f"Pagar.me API returned invalid JSON for {method} {path}",
                            status_code=resp.status_code,
                        )

            except httpx.TimeoutException:
                logger.warning(
                    f"Pagar.me API {method} {path} timed out, "
                    f"attempt {attempt + 1}/{_MAX_RETRIES + 1}"
                )
                last_exc = PagarMeApiError(
                    f"Pagar.me API timeout for {method} {path}",
                    status_code=408,
                )
                if attempt < _MAX_RETRIES:
                    await asyncio.sleep(_RETRY_DELAY * (attempt + 1))
                    continue
                raise last_exc

            except httpx.RequestError as exc:
                logger.warning(
                    f"Pagar.me API {method} {path} request error: {exc}, "
                    f"attempt {attempt + 1}/{_MAX_RETRIES + 1}"
                )
                last_exc = PagarMeApiError(
                    f"Pagar.me API request error: {exc}",
                    status_code=0,
                )
                if attempt < _MAX_RETRIES:
                    await asyncio.sleep(_RETRY_DELAY * (attempt + 1))
                    continue
                raise last_exc

        raise last_exc or PagarMeApiError("Unexpected error in Pagar.me client")

    # ------------------------------------------------------------------
    # Orders & charges (one-off charges: Pix, boleto, card via checkout)
    # ------------------------------------------------------------------

    async def create_order(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return await self._request("POST", "/orders", json=body)

    async def get_order(self, order_id: str) -> Dict[str, Any]:
        return await self._request("GET", f"/orders/{order_id}")

    async def get_charge(self, charge_id: str) -> Dict[str, Any]:
        return await self._request("GET", f"/charges/{charge_id}")

    async def cancel_charge(self, charge_id: str) -> Dict[str, Any]:
        return await self._request("POST", f"/charges/{charge_id}/cancel")

    async def create_payment_link(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """Create a Pagar.me hosted checkout link (POST /paymentlinks)."""
        return await self._request("POST", "/paymentlinks", json=body)

    # ------------------------------------------------------------------
    # Recurrence: plans & subscriptions (SaaS billing)
    # ------------------------------------------------------------------

    async def create_plan(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return await self._request("POST", "/plans", json=body)

    async def list_plans(self) -> Dict[str, Any]:
        return await self._request("GET", "/plans")

    async def create_subscription(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return await self._request("POST", "/subscriptions", json=body)

    async def get_subscription(self, subscription_id: str) -> Dict[str, Any]:
        return await self._request("GET", f"/subscriptions/{subscription_id}")

    async def update_subscription(
        self, subscription_id: str, body: Dict[str, Any]
    ) -> Dict[str, Any]:
        return await self._request("PATCH", f"/subscriptions/{subscription_id}", json=body)

    async def cancel_subscription(
        self, subscription_id: str, cancel_pending_invoices: bool = True
    ) -> Dict[str, Any]:
        return await self._request(
            "POST",
            f"/subscriptions/{subscription_id}/cancel",
            json={"cancel_pending_invoices": cancel_pending_invoices},
        )
