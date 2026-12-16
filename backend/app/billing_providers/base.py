from abc import ABC, abstractmethod
from typing import Optional, Dict, Any


class BaseBillingProvider(ABC):
    """Abstract base for billing providers.

    This is SEPARATE from the payment provider that handles charges.
    Billing providers handle platform subscriptions only.
    """

    @property
    @abstractmethod
    def name(self) -> str: ...

    @abstractmethod
    async def create_subscription(
        self,
        plan_code: str,
        organization_id: int,
        payment_method: str = "boleto",
        customer: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Create a subscription in the billing provider.

        Args:
            plan_code: Local plan code (free/essencial/pro/empresas).
            organization_id: Tenant organization id.
            payment_method: "boleto" (direct subscription) or "credit_card"
                (hosted checkout — raw card data never touches PayFlow).
            customer: Real organization data for the provider customer
                (name, email, document, phone — all optional except name).
                Providers fall back to a technical customer when omitted.
        """
        ...

    @abstractmethod
    async def cancel_subscription(
        self, provider_subscription_id: str
    ) -> Dict[str, Any]:
        """Cancel a subscription in the billing provider."""
        ...

    @abstractmethod
    async def change_plan(
        self, provider_subscription_id: str, new_plan_code: str
    ) -> Dict[str, Any]:
        """Change the plan of an existing subscription."""
        ...

    @abstractmethod
    async def reactivate_subscription(
        self, provider_subscription_id: str
    ) -> Dict[str, Any]:
        """Reactivate a cancelled subscription."""
        ...
