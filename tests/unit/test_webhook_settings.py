import pytest

from config.settings import Settings


def test_production_requires_webhook_secret_and_redis():
    settings = Settings(
        app_env="production",
        debug=False,
        allowed_origins=["https://example.com"],
        api_key="test-api-key",
        openai_api_key="test-provider-key",
        webhook_shared_secret=None,
        redis_url=None,
    )

    with pytest.raises(ValueError) as exc_info:
        settings.validate_production()

    message = str(exc_info.value)
    assert "WEBHOOK_SHARED_SECRET" in message
    assert "REDIS_URL" in message


def test_production_accepts_webhook_configuration():
    settings = Settings(
        app_env="production",
        debug=False,
        allowed_origins=["https://example.com"],
        api_key="test-api-key",
        openai_api_key="test-provider-key",
        webhook_shared_secret="test-webhook-secret",
        redis_url="redis://localhost:6379/0",
    )

    settings.validate_production()
