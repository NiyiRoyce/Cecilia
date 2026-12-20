from app.main import create_app
from config.settings import settings


def test_app_uses_cecilia_branding():
    application = create_app()

    assert settings.app_name == "Cecilia"
    assert application.openapi()["info"]["title"] == "Cecilia"
    assert (
        application.openapi()["info"]["description"] == "Cecilia customer support API"
    )
    assert (
        application.openapi()["paths"]["/api/v1/chat"]["post"]["description"]
        == "Process a user message through Cecilia's customer support system"
    )
