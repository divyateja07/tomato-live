"""Runtime settings. Secrets are injected, never committed."""
from dataclasses import dataclass
import os
import secrets


def flag(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    database_path: str
    jwt_secret: str
    webhook_secret: str
    eval_enabled: bool = False
    demo_password: str = ""
    admin_password: str = ""
    token_hours: int = 24
    dispatch_radius_km: float = 10.0
    offer_seconds: int = 30
    offline_seconds: int = 60
    retry_seconds: float = 2.0
    worker_poll_seconds: float = 0.25
    sse_poll_seconds: float = 0.5
    rate_limit_per_minute: int = 1800
    support_model_url: str = ""
    support_model_token: str = ""
    support_model: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        jwt_secret = os.getenv("JWT_SECRET", "")
        webhook_secret = os.getenv("PAYMENT_WEBHOOK_SECRET", "")
        if not jwt_secret or not webhook_secret:
            if flag("ALLOW_INSECURE_LOCAL"):
                jwt_secret = jwt_secret or secrets.token_hex(32)
                webhook_secret = webhook_secret or secrets.token_hex(32)
            else:
                raise RuntimeError("Set JWT_SECRET and PAYMENT_WEBHOOK_SECRET before starting.")
        if len(jwt_secret) < 32 or jwt_secret.startswith("REPLACE_"):
            raise RuntimeError("JWT_SECRET must contain at least 32 characters.")
        if webhook_secret.startswith("REPLACE_"):
            raise RuntimeError("Replace the payment webhook secret placeholder.")
        return cls(
            database_path=os.getenv("DATABASE_PATH", "./data/tomato.db"),
            jwt_secret=jwt_secret,
            webhook_secret=webhook_secret,
            eval_enabled=flag("ENABLE_EVAL"),
            demo_password=os.getenv("DEMO_PASSWORD", ""),
            admin_password=os.getenv("ADMIN_PASSWORD", ""),
            dispatch_radius_km=float(os.getenv("DISPATCH_RADIUS_KM", "10")),
            rate_limit_per_minute=int(os.getenv("RATE_LIMIT_PER_MINUTE", "1800")),
            support_model_url=os.getenv("SUPPORT_MODEL_URL", ""),
            support_model_token=os.getenv("SUPPORT_MODEL_TOKEN", ""),
            support_model=os.getenv("SUPPORT_MODEL", ""),
        )
