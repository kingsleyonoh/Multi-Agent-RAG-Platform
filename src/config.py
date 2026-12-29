"""Application configuration using Pydantic settings.

Validates all PRD §14 environment variables on startup. Required fields
raise ``ValidationError`` when missing; optional fields apply defaults
from the PRD specification.

Usage::

    from src.config import get_settings
    settings = get_settings()
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Validated application settings loaded from environment / .env file.

    Required fields have no default and will raise ``ValidationError``
    if the corresponding env var is absent.
    """

    # ------------------------------------------------------------------
    # Server
    # ------------------------------------------------------------------
    HOST: str = "0.0.0.0"
    PORT: int = Field(default=8008, ge=1, le=65535)
    ENV: Literal["development", "production", "testing"] = "development"
    API_KEYS: str = "dev-key-1"
    LOG_LEVEL: Literal["debug", "info", "warning", "error"] = "info"

    # ------------------------------------------------------------------
    # CORS (fail-closed: empty denies all cross-origin browser requests)
    # ------------------------------------------------------------------
    CORS_ORIGINS: str = ""
    CORS_ALLOW_CREDENTIALS: bool = False

    # ------------------------------------------------------------------
    # Payload & Ingestion Bounds
    # ------------------------------------------------------------------
    MAX_UPLOAD_BYTES: int = Field(default=10 * 1024 * 1024, ge=1024)
    MAX_DOCUMENT_CHARS: int = Field(default=500_000, ge=1000)
    MAX_CHUNKS_PER_DOCUMENT: int = Field(default=1000, ge=1)
    MAX_URL_RESPONSE_BYTES: int = Field(default=5 * 1024 * 1024, ge=1024)
    MAX_PDF_PAGES: int = Field(default=200, ge=1)

    # ------------------------------------------------------------------
    # Databases (required — no usable defaults)
    # ------------------------------------------------------------------
    DATABASE_URL: str
    NEO4J_URI: str
    NEO4J_USER: str = "neo4j"
    NEO4J_PASSWORD: str = "devpass1"
    REDIS_URL: str

    # ------------------------------------------------------------------
    # LLM Provider (required — no usable default for API key)
    # ------------------------------------------------------------------
    OPENROUTER_API_KEY: str
    OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"
    OPENROUTER_APP_NAME: str = "multi-agent-rag-platform"

    # ------------------------------------------------------------------
    # LLM Model Selection
    # ------------------------------------------------------------------
    DEFAULT_MODEL: str = "openai/gpt-4o-mini"
    EMBEDDING_MODEL: str = "openai/text-embedding-3-small"
    MEMORY_SUMMARY_MODEL: str = "google/gemini-2.0-flash-exp"
    EVAL_JUDGE_MODEL: str = "openai/gpt-4o-mini"

    # ------------------------------------------------------------------
    # RAG Configuration
    # ------------------------------------------------------------------
    CHUNK_SIZE: int = Field(default=512, ge=1)
    CHUNK_OVERLAP: int = Field(default=50, ge=0)
    RETRIEVAL_TOP_K: int = Field(default=10, ge=1)
    RERANK_TOP_N: int = Field(default=5, ge=1)
    SIMILARITY_THRESHOLD: float = Field(default=0.7, ge=0.0, le=1.0)

    # ------------------------------------------------------------------
    # Guardrails
    # ------------------------------------------------------------------
    GUARDRAIL_INJECTION_THRESHOLD: float = Field(default=0.8, ge=0.0, le=1.0)
    GUARDRAIL_PII_MODE: Literal["flag", "redact", "block"] = "flag"

    # ------------------------------------------------------------------
    # Cache
    # ------------------------------------------------------------------
    CACHE_SIMILARITY_THRESHOLD: float = Field(default=0.95, ge=0.0, le=1.0)
    CACHE_TTL_HOURS: int = Field(default=24, ge=1)

    # ------------------------------------------------------------------
    # Agents
    # ------------------------------------------------------------------
    MAX_TOOL_CALLS_PER_TURN: int = Field(default=5, ge=1)
    MOCK_LLM: bool = False

    # ------------------------------------------------------------------
    # Cost Management
    # ------------------------------------------------------------------
    DAILY_COST_LIMIT_USD: float = Field(default=10.0, ge=0.0)

    # ------------------------------------------------------------------
    # MCP
    # ------------------------------------------------------------------
    MCP_SERVER_PORT: int = Field(default=3001, ge=1, le=65535)
    MCP_TRANSPORT: Literal["stdio", "sse"] = "stdio"

    # ------------------------------------------------------------------
    # Feature Flags
    # ------------------------------------------------------------------
    DEMO_MODE: bool = False

    # ------------------------------------------------------------------
    # Test
    # ------------------------------------------------------------------
    TEST_DATABASE_URL: str | None = None
    TEST_REDIS_URL: str | None = None

    # ------------------------------------------------------------------
    # Computed environment helpers
    # ------------------------------------------------------------------
    @property
    def is_production(self) -> bool:
        """True when running in production environment."""
        return self.ENV == "production"

    @property
    def is_testing(self) -> bool:
        """True when running in test environment."""
        return self.ENV == "testing"

    @property
    def debug(self) -> bool:
        """True when running in development (enables verbose logging, etc.)."""
        return self.ENV == "development"

    def get_cors_origins(self) -> list[str]:
        """Parse and validate CORS allowed origins (fail-closed).

        Empty ``CORS_ORIGINS`` returns ``[]`` (no cross-origin access).
        Wildcard ``*`` is rejected when ``CORS_ALLOW_CREDENTIALS`` is
        enabled or when running in production.
        """
        origins = [
            o.strip().rstrip("/")
            for o in self.CORS_ORIGINS.split(",")
            if o.strip()
        ]
        if "*" in origins:
            if self.is_production:
                raise ValueError(
                    "Wildcard '*' CORS_ORIGINS is forbidden in production."
                )
            if self.CORS_ALLOW_CREDENTIALS:
                raise ValueError(
                    "Wildcard '*' CORS_ORIGINS cannot be combined with CORS_ALLOW_CREDENTIALS=True."
                )
        for origin in origins:
            if origin != "*" and not (
                origin.startswith("http://") or origin.startswith("https://")
            ):
                raise ValueError(
                    f"Invalid CORS origin '{origin}': must start with http:// or https://"
                )
        return origins

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "case_sensitive": True,
    }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached singleton of the validated settings."""
    return Settings()
