import pytest

from rag_lab.config import Settings, validate_startup_configuration


def production_settings() -> Settings:
    return Settings(
        _env_file=None,
        environment="production",
        auth_mode="jwt",
        auth_issuer="https://tenant.example/",
        auth_audience="https://api.example/",
        auth_jwks_url="https://tenant.example/.well-known/jwks.json",
        llm_api_key="configured-outside-git",
        database_url="postgresql+psycopg://app:strong-password@postgres:5432/rag_lab",
        minio_root_password="configured-outside-git",
    )


def test_production_startup_validation_accepts_non_development_credentials() -> None:
    validate_startup_configuration(production_settings())


@pytest.mark.parametrize(
    "field",
    ["llm_api_key", "database_url", "minio_root_password"],
)
def test_production_startup_validation_rejects_missing_or_development_secret(field: str) -> None:
    config = production_settings()
    if field == "llm_api_key":
        config.llm_api_key = None
    elif field == "database_url":
        config.database_url = "postgresql+psycopg://rag_lab:rag_lab_dev@postgres:5432/rag_lab"
    else:
        config.minio_root_password = "rag_lab_minio_dev"

    with pytest.raises(ValueError, match="unsafe production configuration"):
        validate_startup_configuration(config)


def test_non_production_configuration_keeps_existing_explicit_development_mode() -> None:
    validate_startup_configuration(
        Settings(_env_file=None, environment="development", auth_mode="development")
    )
