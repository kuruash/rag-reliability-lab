from typing import Literal
from urllib.parse import urlsplit

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_CORS_METHODS = frozenset({"GET", "POST", "PUT", "DELETE", "OPTIONS"})
_CORS_HEADERS = frozenset({"authorization", "content-type"})


def _csv_values(value: str, name: str) -> tuple[str, ...]:
    values = tuple(item.strip() for item in value.split(",") if item.strip())
    if not values or any("*" in item for item in values):
        raise ValueError(f"{name} must contain explicit non-wildcard values")
    return values


def _validate_origins(value: str, environment: str) -> tuple[str, ...]:
    origins = _csv_values(value, "cors_allowed_origins")
    for origin in origins:
        parsed = urlsplit(origin)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("cors_allowed_origins must contain valid origins only")
        if environment == "production" and parsed.scheme != "https":
            raise ValueError("production CORS origins must use HTTPS")
    return origins


class Settings(BaseSettings):
    """Application configuration loaded from environment variables or .env."""

    app_name: str = "RAG Reliability Lab"
    environment: Literal["development", "test", "production"] = "production"
    auth_mode: Literal["development", "jwt"] = "jwt"
    auth_issuer: str = "https://invalid.invalid/"
    auth_audience: str = "rag-lab-api"
    auth_jwks_url: str = "https://invalid.invalid/.well-known/jwks.json"
    auth_jwks_cache_seconds: float = 300.0
    auth_timeout_seconds: float = 5.0
    auth_clock_skew_seconds: float = 30.0
    auth_allowed_algorithms: str = "RS256"
    cors_allowed_origins: str = "https://invalid.invalid"
    cors_allowed_methods: str = "GET,POST,PUT,DELETE,OPTIONS"
    cors_allowed_headers: str = "Authorization,Content-Type"
    database_url: str = "postgresql+psycopg://rag_lab:rag_lab_dev@localhost:55433/rag_lab"
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: str | None = None
    qdrant_timeout_seconds: float = 5.0
    qdrant_collection: str = "rag-lab-document-chunks"
    qdrant_upsert_batch_size: int = 64
    search_overfetch_factor: int = 3
    search_max_top_k: int = 50
    search_max_candidates: int = 200
    search_consistency_retries: int = 1
    minio_endpoint: str = "http://localhost:9000"
    minio_root_user: str = "rag_lab_minio"
    minio_root_password: str = "rag_lab_minio_dev"
    minio_bucket: str = "rag-lab-documents"
    minio_secure: bool = False
    minio_region: str = "us-east-1"
    max_upload_size_bytes: int = 10 * 1024 * 1024
    chunk_size: int = 1000
    chunk_overlap: int = 100
    embedding_model: str = "sentence-transformers/all-MiniLM-L6-v2"
    embedding_model_revision: str = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
    embedding_batch_size: int = 32
    embedding_dimension: int = 384
    embedding_distance: str = "Cosine"
    llm_provider: str = "openai_compatible"
    llm_model: str = "gpt-4o-mini"
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str | None = None
    llm_timeout_seconds: float = 30.0
    llm_max_output_tokens: int = 500
    llm_temperature: float = 0.0
    llm_context_max_characters: int = 12000
    redis_url: str = "redis://localhost:6379/0"
    redis_timeout_seconds: float = 5.0
    redis_stream: str = "rag-lab-ingestion"
    outbox_dispatch_batch_size: int = 50
    outbox_dispatch_poll_interval_seconds: float = 2.0
    outbox_claim_lease_seconds: float = 30.0
    outbox_retry_backoff_seconds: float = 5.0
    redis_consumer_group: str = "rag-lab-ingestion-workers"
    redis_consumer_batch_size: int = 10
    redis_block_timeout_ms: int = 1000
    redis_reclaim_idle_seconds: float = 30.0
    worker_job_lease_seconds: float = 60.0
    worker_lease_heartbeat_seconds: float = 15.0
    worker_max_attempts: int = 3
    worker_retry_base_seconds: float = 5.0
    worker_retry_max_seconds: float = 300.0
    worker_retry_jitter_seconds: float = 0.0
    reconciliation_batch_size: int = 100

    @model_validator(mode="after")
    def validate_chunking_configuration(self) -> "Settings":
        if self.environment == "production" and self.auth_mode != "jwt":
            raise ValueError("production requires auth_mode=jwt")
        if self.auth_mode == "jwt" and not all(
            value.strip() for value in (self.auth_issuer, self.auth_audience, self.auth_jwks_url)
        ):
            raise ValueError("JWT authentication requires issuer, audience, and JWKS URL")
        if self.environment == "production" and not (self.auth_jwks_url or "").startswith(
            "https://"
        ):
            raise ValueError("production JWKS URL must use HTTPS")
        _validate_origins(self.cors_allowed_origins, self.environment)
        methods = {
            method.upper()
            for method in _csv_values(self.cors_allowed_methods, "cors_allowed_methods")
        }
        if methods != _CORS_METHODS:
            raise ValueError("cors_allowed_methods must be GET,POST,PUT,DELETE,OPTIONS")
        headers = {
            header.lower()
            for header in _csv_values(self.cors_allowed_headers, "cors_allowed_headers")
        }
        if headers != _CORS_HEADERS:
            raise ValueError("cors_allowed_headers must be Authorization,Content-Type")
        algorithms = [value.strip() for value in self.auth_allowed_algorithms.split(",")]
        if not algorithms or any(
            algorithm not in {"RS256", "RS384", "RS512", "ES256", "ES384", "ES512"}
            for algorithm in algorithms
        ):
            raise ValueError(
                "auth_allowed_algorithms must contain only supported asymmetric algorithms"
            )
        if self.auth_jwks_cache_seconds <= 0:
            raise ValueError("auth_jwks_cache_seconds must be greater than zero")
        if self.auth_timeout_seconds <= 0:
            raise ValueError("auth_timeout_seconds must be greater than zero")
        if self.auth_clock_skew_seconds < 0:
            raise ValueError("auth_clock_skew_seconds must not be negative")
        if self.chunk_size <= 0:
            raise ValueError("chunk_size must be greater than zero")
        if self.chunk_overlap < 0 or self.chunk_overlap >= self.chunk_size:
            raise ValueError("chunk_overlap must be at least zero and less than chunk_size")
        if self.qdrant_upsert_batch_size <= 0:
            raise ValueError("qdrant_upsert_batch_size must be greater than zero")
        if self.search_overfetch_factor <= 0:
            raise ValueError("search_overfetch_factor must be greater than zero")
        if self.search_max_top_k <= 0:
            raise ValueError("search_max_top_k must be greater than zero")
        if self.search_max_candidates < self.search_max_top_k:
            raise ValueError("search_max_candidates must be at least search_max_top_k")
        if self.search_consistency_retries < 0:
            raise ValueError("search_consistency_retries must not be negative")
        if self.embedding_batch_size <= 0:
            raise ValueError("embedding_batch_size must be greater than zero")
        if self.embedding_dimension <= 0:
            raise ValueError("embedding_dimension must be greater than zero")
        if self.embedding_distance != "Cosine":
            raise ValueError("embedding_distance must be Cosine")
        if self.llm_timeout_seconds <= 0:
            raise ValueError("llm_timeout_seconds must be greater than zero")
        if self.llm_max_output_tokens <= 0:
            raise ValueError("llm_max_output_tokens must be greater than zero")
        if self.llm_temperature < 0:
            raise ValueError("llm_temperature must not be negative")
        if self.llm_context_max_characters <= 0:
            raise ValueError("llm_context_max_characters must be greater than zero")
        if self.redis_timeout_seconds <= 0:
            raise ValueError("redis_timeout_seconds must be greater than zero")
        if not self.redis_stream.strip():
            raise ValueError("redis_stream must not be empty")
        if self.outbox_dispatch_batch_size <= 0:
            raise ValueError("outbox_dispatch_batch_size must be greater than zero")
        if self.outbox_dispatch_poll_interval_seconds <= 0:
            raise ValueError("outbox_dispatch_poll_interval_seconds must be greater than zero")
        if self.outbox_claim_lease_seconds <= 0:
            raise ValueError("outbox_claim_lease_seconds must be greater than zero")
        if self.outbox_retry_backoff_seconds < 0:
            raise ValueError("outbox_retry_backoff_seconds must not be negative")
        if not self.redis_consumer_group.strip():
            raise ValueError("redis_consumer_group must not be empty")
        if self.redis_consumer_batch_size <= 0:
            raise ValueError("redis_consumer_batch_size must be greater than zero")
        if self.redis_block_timeout_ms <= 0:
            raise ValueError("redis_block_timeout_ms must be greater than zero")
        if self.redis_reclaim_idle_seconds <= 0:
            raise ValueError("redis_reclaim_idle_seconds must be greater than zero")
        if self.worker_job_lease_seconds <= 0:
            raise ValueError("worker_job_lease_seconds must be greater than zero")
        if self.worker_lease_heartbeat_seconds <= 0:
            raise ValueError("worker_lease_heartbeat_seconds must be greater than zero")
        if self.worker_lease_heartbeat_seconds >= self.worker_job_lease_seconds:
            raise ValueError("worker_lease_heartbeat_seconds must be shorter than the job lease")
        if self.worker_max_attempts <= 0:
            raise ValueError("worker_max_attempts must be greater than zero")
        if self.worker_retry_base_seconds <= 0:
            raise ValueError("worker_retry_base_seconds must be greater than zero")
        if self.worker_retry_max_seconds < self.worker_retry_base_seconds:
            raise ValueError("worker_retry_max_seconds must not be less than the retry base")
        if self.worker_retry_jitter_seconds < 0:
            raise ValueError("worker_retry_jitter_seconds must not be negative")
        if self.reconciliation_batch_size <= 0:
            raise ValueError("reconciliation_batch_size must be greater than zero")
        return self

    @property
    def cors_allowed_origins_list(self) -> list[str]:
        return list(_validate_origins(self.cors_allowed_origins, self.environment))

    @property
    def cors_allowed_methods_list(self) -> list[str]:
        return list(_csv_values(self.cors_allowed_methods, "cors_allowed_methods"))

    @property
    def cors_allowed_headers_list(self) -> list[str]:
        return list(_csv_values(self.cors_allowed_headers, "cors_allowed_headers"))

    model_config = SettingsConfigDict(env_file=".env", env_prefix="RAG_LAB_", extra="ignore")


settings = Settings()


def validate_startup_configuration(
    config: Settings = settings, *, role: Literal["api", "worker", "dispatcher"] = "api"
) -> None:
    """Fail closed for production process startup when sensitive config is unsafe."""

    if config.environment != "production":
        return
    errors: list[str] = []
    if config.auth_mode != "jwt":
        errors.append("RAG_LAB_AUTH_MODE must be jwt")
    if not config.auth_issuer or not config.auth_audience or not config.auth_jwks_url:
        errors.append("Auth0 issuer, audience, and JWKS URL are required")
    if role == "api" and config.llm_provider == "openai_compatible" and not config.llm_api_key:
        errors.append("RAG_LAB_LLM_API_KEY is required for the configured LLM provider")
    if "rag_lab_dev" in config.database_url:
        errors.append("the development database credential must not be used in production")
    if role != "dispatcher" and config.minio_root_password in {"", "rag_lab_minio_dev"}:
        errors.append("the development MinIO credential must not be used in production")
    if errors:
        raise ValueError("unsafe production configuration: " + "; ".join(errors))
