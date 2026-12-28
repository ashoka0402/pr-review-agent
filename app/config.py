"""Validated, environment-driven application configuration."""

from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    ENVIRONMENT: Literal["development", "production", "test"] = "development"
    PORT: int = Field(8000, ge=1, le=65535)
    GITHUB_APP_ID: str = ""
    GITHUB_PRIVATE_KEY: SecretStr = SecretStr("")
    GITHUB_WEBHOOK_SECRET: SecretStr = SecretStr("")
    GITHUB_API_URL: str = "https://api.github.com"
    LLM_PROVIDER: Literal["openai", "anthropic"] = "anthropic"
    ANTHROPIC_API_KEY: SecretStr = SecretStr("")
    OPENAI_API_KEY: SecretStr = SecretStr("")
    LLM_MODEL: str = "claude-sonnet-4-20250514"
    LLM_ROUTINE_MODEL: str = ""
    LLM_MAX_TOKENS: int = Field(4096, ge=512, le=16384)
    LLM_MAX_INPUT_BYTES: int = Field(60000, ge=4000, le=500000)
    LLM_TEMPERATURE: float = Field(0.0, ge=0, le=1)
    LLM_MAX_CALLS: int = Field(3, ge=1, le=5)
    LLM_MAX_INPUT_TOKENS_PER_JOB: int = Field(180000, ge=4000)
    LLM_MAX_OUTPUT_TOKENS_PER_JOB: int = Field(12288, ge=512)
    # The server's provider account may only pay for explicitly selected repositories.
    SELF_HOSTED_REPOSITORY_IDS: list[int] = Field(default_factory=list)
    ALLOW_PRIVATE_REPOSITORIES: bool = False
    AUTO_APPROVE: bool = False
    ENABLE_LINTING: bool = True
    ENABLE_SECURITY_SCAN: bool = True
    ENABLE_COMPLEXITY_ANALYSIS: bool = True
    CYCLOMATIC_COMPLEXITY_THRESHOLD: int = Field(10, ge=1)
    MAINTAINABILITY_INDEX_THRESHOLD: int = Field(20, ge=0, le=100)
    BANDIT_SEVERITY_LEVEL: Literal["LOW", "MEDIUM", "HIGH"] = "MEDIUM"
    AGENT_MAX_ITERATIONS: int = Field(2, ge=0, le=4)
    AGENT_CONFIDENCE_THRESHOLD: float = Field(0.8, ge=0, le=1)
    MAX_DIFF_SIZE_BYTES: int = Field(250000, ge=1024, le=1000000)
    MAX_FILES_PER_PR: int = Field(100, ge=1, le=300)
    MAX_FILE_BYTES: int = Field(100000, ge=1024, le=1000000)
    MAX_CONTEXT_FILES: int = Field(12, ge=0, le=40)
    MAX_WEBHOOK_BYTES: int = Field(1000000, ge=1024)
    REVIEW_TIMEOUT_SECONDS: int = Field(300, ge=15, le=1800)
    ANALYZER_TIMEOUT_SECONDS: int = Field(30, ge=1, le=120)
    MAX_JOB_ATTEMPTS: int = Field(3, ge=1, le=5)
    WORKER_CONCURRENCY: int = Field(2, ge=1, le=8)
    MAX_QUEUED_JOBS: int = Field(500, ge=1)
    MAX_INSTALLATION_JOBS: int = Field(30, ge=1)
    DATABASE_PATH: str = "data/reviews.sqlite3"
    CACHE_MAX_ENTRIES: int = Field(1000, ge=0)
    LARGE_DIFF_THRESHOLD_LINES: int = Field(500, ge=1)
    CRITICAL_FILE_PATTERNS: Annotated[list[str], NoDecode] = [
        "*/migrations/*",
        "*/auth/*",
        "*settings.py",
        "*config*",
        "Dockerfile",
        "docker-compose.yml",
        ".github/workflows/*",
    ]
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    LOG_FORMAT: Literal["json", "text"] = "json"
    ENABLE_METRICS: bool = True
    ERROR_TRACKING_ENABLED: bool = False
    SENTRY_DSN: str = ""
    S3_ENABLED: bool = False
    AWS_REGION: str = "us-east-1"
    AWS_ACCESS_KEY_ID: SecretStr = SecretStr("")
    AWS_SECRET_ACCESS_KEY: SecretStr = SecretStr("")
    S3_BUCKET_NAME: str = ""
    S3_REVIEWS_PREFIX: str = "reviews/"
    S3_LOGS_PREFIX: str = "logs/"

    @field_validator("CRITICAL_FILE_PATTERNS", mode="before")
    @classmethod
    def parse_patterns(cls, value):
        if isinstance(value, str):
            if value.lstrip().startswith("["):
                import json

                return json.loads(value)
            return [x.strip() for x in value.split(",") if x.strip()]
        return value

    @field_validator("GITHUB_PRIVATE_KEY", mode="before")
    @classmethod
    def parse_key(cls, value):
        if isinstance(value, str):
            return value.replace("\\n", "\n")
        return value

    @model_validator(mode="after")
    def validate_limits(self):
        if any(repository_id <= 0 for repository_id in self.SELF_HOSTED_REPOSITORY_IDS):
            raise ValueError("Self-hosted repository IDs must be positive")
        if self.S3_ENABLED and not self.S3_BUCKET_NAME:
            raise ValueError("S3_BUCKET_NAME is required when S3_ENABLED")
        if self.LLM_MAX_OUTPUT_TOKENS_PER_JOB < self.LLM_MAX_TOKENS:
            raise ValueError("LLM output job budget must cover one request")
        return self

    def readiness(self) -> dict[str, bool]:
        key = self.OPENAI_API_KEY if self.LLM_PROVIDER == "openai" else self.ANTHROPIC_API_KEY
        return {
            "self_host_repository_allowlist": bool(self.SELF_HOSTED_REPOSITORY_IDS),
            "github_app": bool(self.GITHUB_APP_ID),
            "github_key": bool(self.GITHUB_PRIVATE_KEY.get_secret_value()),
            "webhook_secret": bool(self.GITHUB_WEBHOOK_SECRET.get_secret_value()),
            "llm_key": bool(key.get_secret_value()),
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
