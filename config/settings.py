from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Optional, List, Literal

from dotenv import load_dotenv

load_dotenv()


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=False,
    )

    # App settings
    app_name: str = "AI Support Agent"
    app_version: str = Field(default="1.0.0")
    app_env: str = Field(default="development")
    debug: bool = Field(default=False)
    host: str = Field(default="0.0.0.0")
    port: int = Field(default=8000)
    api_key: Optional[str] = Field(default=None)
    allowed_origins: List[str] = Field(default_factory=list)

    # Rate limiting
    rate_limit_enabled: bool = Field(default=True)
    rate_limit_requests_per_minute: int = Field(default=60)
    llm_max_concurrent_requests: int = Field(default=100, gt=0)
    llm_concurrency_lease_seconds: int = Field(default=600, gt=0)

    # LLM settings
    openai_api_key: Optional[str] = Field(default=None)
    anthropic_api_key: Optional[str] = Field(default=None)
    default_model: str = Field(default="gpt-4o-mini")
    fallback_model: str = Field(default="claude-3-haiku")
    default_llm_provider: Literal["openai", "anthropic"] = "openai"
    fallback_provider: Optional[Literal["openai", "anthropic"]] = "anthropic"
    llm_routing_strategy: str = Field(default="cost")

    # Memory settings
    redis_url: Optional[str] = Field(default=None)
    enable_rag: bool = Field(default=True)

    # Tenant plan quotas. Zero disables a quota dimension.
    free_plan_requests_per_day: int = Field(default=100, ge=0)
    paid_plan_requests_per_day: int = Field(default=1000, ge=0)
    enterprise_plan_requests_per_day: int = Field(default=0, ge=0)
    free_plan_concurrent_requests: int = Field(default=2, ge=0)
    paid_plan_concurrent_requests: int = Field(default=10, ge=0)
    enterprise_plan_concurrent_requests: int = Field(default=0, ge=0)
    free_plan_monthly_tokens: int = Field(default=0, ge=0)
    paid_plan_monthly_tokens: int = Field(default=0, ge=0)
    enterprise_plan_monthly_tokens: int = Field(default=0, ge=0)
    free_plan_monthly_cost_usd: float = Field(default=0, ge=0)
    paid_plan_monthly_cost_usd: float = Field(default=0, ge=0)
    enterprise_plan_monthly_cost_usd: float = Field(default=0, ge=0)

    # Knowledge base settings
    rag_vector_store_path: str = Field(default="./vector_store")
    rag_vector_store_host: Optional[str] = Field(default=None)
    rag_vector_store_port: int = Field(default=8000, gt=0, le=65535)
    rag_vector_store_ssl: bool = Field(default=False)
    rag_chunk_size: int = Field(default=1000)
    rag_chunk_overlap: int = Field(default=200)
    rag_max_results: int = Field(default=5)
    rag_score_threshold: float = Field(default=0.7)

    # Observability
    log_level: str = Field(default="INFO")
    otlp_endpoint: Optional[str] = Field(default=None)
    # Webhook settings
    webhook_shared_secret: Optional[str] = Field(default=None)
    webhook_shared_secret_previous: Optional[str] = Field(default=None)
    webhook_handler: Optional[str] = Field(default=None)
    webhook_idempotency_ttl_seconds: int = Field(default=30 * 24 * 3600, gt=0)
    session_idempotency_ttl_seconds: int = Field(default=24 * 3600, gt=0)
    execution_idempotency_ttl_seconds: int = Field(default=24 * 3600, gt=0)
    chat_idempotency_ttl_seconds: int = Field(default=24 * 3600, gt=0)

    @property
    def is_development(self) -> bool:
        return self.app_env.lower() == "development"

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"

    def validate_production(self) -> None:
        if not self.is_production:
            return

        errors = []

        if self.debug:
            errors.append("DEBUG mode cannot be enabled in production (debug=True)")

        if not self.allowed_origins or "*" in self.allowed_origins:
            errors.append("ALLOWED_ORIGINS must be explicitly configured in production")

        if not self.rate_limit_enabled:
            errors.append("RATE_LIMIT_ENABLED must be True in production")

        if self.api_key is None:
            errors.append("API_KEY must be set for production deployments")

        if not self.webhook_shared_secret:
            errors.append(
                "WEBHOOK_SHARED_SECRET must be set for production deployments"
            )

        if not self.redis_url:
            errors.append("REDIS_URL must be set for webhook ingestion in production")

        if not (self.openai_api_key or self.anthropic_api_key):
            errors.append(
                "At least one LLM provider API key must be configured in production"
            )

        if errors:
            raise ValueError(
                "Production configuration validation failed:\n"
                + "\n".join(f"  - {e}" for e in errors)
            )

    def validate_llm_config(self) -> None:
        if not self.openai_api_key and not self.anthropic_api_key:
            raise ValueError("At least one LLM provider API key must be configured")

        if self.default_llm_provider not in ["openai", "anthropic"]:
            raise ValueError(
                f"Invalid default_llm_provider: {self.default_llm_provider}"
            )

        if self.fallback_provider and self.fallback_provider not in [
            "openai",
            "anthropic",
        ]:
            raise ValueError(f"Invalid fallback_provider: {self.fallback_provider}")

    def tenant_plan_limits(self, plan: str) -> dict[str, int | float]:
        """Return configured usage limits; zero means unlimited for that dimension."""
        if plan not in {"free", "paid", "enterprise"}:
            raise ValueError(f"Unsupported tenant plan: {plan}")
        return {
            "requests_per_day": getattr(self, f"{plan}_plan_requests_per_day"),
            "concurrent_requests": getattr(self, f"{plan}_plan_concurrent_requests"),
            "monthly_tokens": getattr(self, f"{plan}_plan_monthly_tokens"),
            "monthly_cost_usd": getattr(self, f"{plan}_plan_monthly_cost_usd"),
        }


settings = Settings()
