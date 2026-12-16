from app.billing_providers.base import BaseBillingProvider
from app.billing_providers.fake_billing_provider import FakeBillingProvider
from app.core.config import settings
from app.core.logging import logger


def get_billing_provider(provider_name: str | None = None) -> BaseBillingProvider:
    """Get the billing provider instance.

    This is SEPARATE from get_payment_provider which handles charges.
    Default is 'fake' (no real payments).

    In production, an unknown provider raises ValueError.
    In development/testing/demo, an unknown provider falls back to fake with a warning.
    """
    name = provider_name or settings.PAYFLOW_BILLING_PROVIDER
    env = settings.ENVIRONMENT.lower()

    # Demo mode always forces fake
    if getattr(settings, "ENABLE_DEMO_MODE", False):
        if name != "fake":
            logger.warning(f"Demo mode active: forcing fake billing provider (requested: {name})")
        return FakeBillingProvider()

    if name == "fake":
        return FakeBillingProvider()
    elif name == "pagarme":
        if not settings.PAGARME_SECRET_KEY:
            raise ValueError(
                "PAYFLOW_BILLING_PROVIDER is 'pagarme' but PAGARME_SECRET_KEY is not set. "
                "Configure PAGARME_SECRET_KEY or switch back to PAYFLOW_BILLING_PROVIDER=fake."
            )
        from app.billing_providers.pagarme_billing_provider import PagarMeBillingProvider
        logger.info(f"Using Pagar.me billing provider (environment={settings.PAGARME_ENVIRONMENT})")
        return PagarMeBillingProvider()
    elif name == "stripe_sandbox":
        logger.warning("Stripe sandbox billing provider not fully implemented, falling back to fake")
        return FakeBillingProvider()
    elif name == "mercado_pago_sandbox":
        logger.warning("Mercado Pago sandbox billing provider not fully implemented, falling back to fake")
        return FakeBillingProvider()
    else:
        if env == "production":
            raise ValueError(
                f"Unknown billing provider '{name}' in production environment. "
                f"Set PAYFLOW_BILLING_PROVIDER to a supported value (fake, pagarme, stripe_sandbox, mercado_pago_sandbox)."
            )
        logger.warning(f"Unknown billing provider '{name}' in {env} environment, falling back to fake")
        return FakeBillingProvider()
