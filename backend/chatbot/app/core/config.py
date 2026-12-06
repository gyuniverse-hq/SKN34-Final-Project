from decimal import Decimal
from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration from environment variables (or `.env` in local development)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "local"
    log_level: str = "INFO"
    local_plan_diagnostics_enabled: bool = False
    neo4j_uri: str = "bolt://localhost:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: str | None = None
    redis_url: str | None = None
    chat_database_url: str | None = None
    # The api service owns PostgreSQL; the graph sync job reads the catalog over its HTTP API.
    catalog_api_url: str = "http://localhost:8000"
    # Any OpenAI-compatible Chat Completions endpoint. Unset key or model disables the chatbot.
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str | None = None
    llm_model: str | None = None
    stt_model: str | None = None
    tts_model: str | None = None
    llm_timeout_seconds: float = 30
    input_guard_enabled: bool = False
    # Enable only after all Guard readers support this receipt field.
    input_guard_adverse_status_receipt_enabled: bool = False
    input_guard_api_key: SecretStr | None = None
    input_guard_provider_timeout_seconds: float | None = None
    input_guard_inspection_seconds: float | None = None
    input_guard_parent_seconds: float | None = None
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_base_url: str = "https://cloud.langfuse.com"
    chatbot_ops_token: SecretStr | None = None
    g1_supervisor_enabled: bool = False
    g5_enabled: bool = False
    g5_openai_api_key: str | None = None
    g5_internal_token: str | None = None
    g8_enabled: bool = False
    unified_consultation_enabled: bool = False
    unified_state_contract_enabled: bool = False
    unified_request_token_limit: int = Field(default=200000, ge=1)
    unified_request_cost_limit_usd: Decimal = Field(default=Decimal("0.10"), gt=0)
    unified_max_model_calls: int = Field(default=12, ge=1, le=30)
    unified_max_output_tokens: int = Field(default=4096, ge=1, le=8192)
    # Explicit prices belong to this exact configured model, never to a guessed provider.
    unified_pricing_model: str | None = None
    unified_model_rates_usd_per_million: dict[str, Decimal] = Field(default_factory=dict)
    unified_knowledge_pricing_model: str | None = None
    unified_knowledge_rates_usd_per_million: dict[str, Decimal] = Field(default_factory=dict)
    unified_embedding_pricing_model: str | None = None
    unified_embedding_rates_usd_per_million: dict[str, Decimal] = Field(default_factory=dict)
    g8_parallelism: int = Field(default=2, ge=1, le=3)
    g8_read_retries: int = Field(default=1, ge=0, le=2)
    g8_deadline_seconds: float = Field(default=80, gt=0, lt=90)
    g7_persistence_enabled: bool = False
    g7_memory_enabled: bool = False
    g7_structured_memory_enabled: bool = False
    g7_owner_deletion_guard_enabled: bool = False
    g7_internal_deletion_enabled: bool = False
    g7_internal_deletion_key: SecretStr | None = None
    chat_requests_per_minute: int = 10
    supabase_url: str | None = None
    supabase_publishable_key: str | None = None
    cors_origins: list[str] = []

    @property
    def is_production(self) -> bool:
        return self.env == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
