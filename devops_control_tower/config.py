"""
Configuration management for DevOps Control Tower.
"""

import logging
import os
from typing import Any, Dict, Optional, Tuple, Type

from dotenv import dotenv_values
from pydantic import Field
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

logger = logging.getLogger(__name__)

# Settings that existed as JCT_* before the rename (DEVOPS-CON-5). New settings
# don't belong here: they have no old name to honour.
RENAMED_FROM_JCT = (
    "ALLOWED_REPO_PREFIXES",
    "TRACE_ROOT",
    "API_KEY",
    "API_BASE_URL",
    "REVIEW_AUTO_APPROVE",
    "REVIEW_AUTO_APPROVE_VERDICTS",
    "ACTOR_ID",
    "AUTHORIZED_EXPERIMENTS",
    "LEASE_GRACE_SECONDS",
)


class DeprecatedJctSource(PydanticBaseSettingsSource):
    """Honours the old ``JCT_*`` names where ``DCT_*`` isn't set.

    It is the lowest-priority source, so ``DCT_*`` wins wherever it is set: in
    the environment or in ``.env``.
    """

    def get_field_value(
        self, field: FieldInfo, field_name: str
    ) -> Tuple[Any, str, bool]:
        return None, field_name, False  # unused: __call__ is overridden

    def __call__(self) -> Dict[str, Any]:
        env_file = self.config.get("env_file")
        old: Dict[str, Any] = dict(dotenv_values(env_file)) if env_file else {}
        old.update(os.environ)

        found: Dict[str, Any] = {}
        for name in RENAMED_FROM_JCT:
            new_key, old_key = f"DCT_{name}", f"JCT_{name}"
            if old.get(old_key) is None or new_key in self.current_state:
                continue
            found[new_key] = old[old_key]
            logger.warning("%s is deprecated; set %s instead.", old_key, new_key)
        return found


class Settings(BaseSettings):
    """Application settings."""

    # Application
    app_name: str = Field(default="DevOps Control Tower", validation_alias="APP_NAME")
    debug: bool = Field(default=False, validation_alias="DEBUG")
    environment: str = Field(default="development", validation_alias="ENVIRONMENT")

    # API
    api_host: str = Field(default="0.0.0.0", validation_alias="API_HOST")
    api_port: int = Field(default=8000, validation_alias="API_PORT")
    api_workers: int = Field(default=1, validation_alias="API_WORKERS")

    # Database
    database_url: str = Field(
        default="sqlite:///./devops_control_tower.db", validation_alias="DATABASE_URL"
    )

    # Redis
    redis_url: str = Field(
        default="redis://localhost:6379/0", validation_alias="REDIS_URL"
    )

    # Security
    secret_key: str = Field(
        default="your-secret-key-here", validation_alias="SECRET_KEY"
    )
    access_token_expire_minutes: int = Field(
        default=30, validation_alias="ACCESS_TOKEN_EXPIRE_MINUTES"
    )

    # Monitoring
    enable_metrics: bool = Field(default=True, validation_alias="ENABLE_METRICS")
    metrics_port: int = Field(default=9090, validation_alias="METRICS_PORT")

    # Logging
    log_level: str = Field(default="INFO", validation_alias="LOG_LEVEL")
    log_format: str = Field(default="json", validation_alias="LOG_FORMAT")

    # AI Configuration
    openai_api_key: Optional[str] = Field(
        default=None, validation_alias="OPENAI_API_KEY"
    )
    anthropic_api_key: Optional[str] = Field(
        default=None, validation_alias="ANTHROPIC_API_KEY"
    )

    # Agent Configuration
    max_concurrent_agents: int = Field(
        default=10, validation_alias="MAX_CONCURRENT_AGENTS"
    )
    agent_heartbeat_interval: int = Field(
        default=30, validation_alias="AGENT_HEARTBEAT_INTERVAL"
    )
    agent_timeout_seconds: int = Field(
        default=300, validation_alias="AGENT_TIMEOUT_SECONDS"
    )

    # Workflow Configuration
    max_concurrent_workflows: int = Field(
        default=5, validation_alias="MAX_CONCURRENT_WORKFLOWS"
    )
    workflow_timeout_seconds: int = Field(
        default=3600, validation_alias="WORKFLOW_TIMEOUT_SECONDS"
    )

    # Event Processing
    event_batch_size: int = Field(default=100, validation_alias="EVENT_BATCH_SIZE")
    event_processing_interval: int = Field(
        default=5, validation_alias="EVENT_PROCESSING_INTERVAL"
    )

    # Policy Configuration
    dct_allowed_repo_prefixes: str = Field(
        default="",
        validation_alias="DCT_ALLOWED_REPO_PREFIXES",
        description=(
            "Comma-separated list of allowed repository namespace prefixes "
            "(e.g., 'myorg/,anotherorg/'). Empty string = deny all."
        ),
    )

    # Worker Configuration
    dct_trace_root: str = Field(
        default="file:///var/lib/dct/runs",
        validation_alias="DCT_TRACE_ROOT",
        description="URI for trace storage root. Supports file:// (v0) and s3:// (v2).",
    )
    worker_poll_interval: int = Field(
        default=5,
        validation_alias="WORKER_POLL_INTERVAL",
        description="Seconds between polling for queued tasks.",
    )
    worker_claim_limit: int = Field(
        default=1,
        validation_alias="WORKER_CLAIM_LIMIT",
        description="Number of tasks to claim per poll cycle.",
    )

    # Authentication (DEVOPS-CON-5); see auth.py
    dct_agent_keys: str = Field(
        default="",
        validation_alias="DCT_AGENT_KEYS",
        description=(
            "JSON object mapping identities to API keys, e.g. "
            '{"Claude@codejourney": "<key>", "human/george": "<key>"}.'
        ),
    )
    dct_api_key: Optional[str] = Field(
        default=None,
        validation_alias="DCT_API_KEY",
        description="Older shared API key. It carries no identity: read-only.",
    )

    # ChatGPT Actions Integration
    dct_api_base_url: str = Field(
        default="http://localhost:8000",
        validation_alias="DCT_API_BASE_URL",
        description="Public base URL for OpenAPI spec (used by ChatGPT Actions).",
    )

    # Review Configuration (Step 5: Review → Merge Gate)
    dct_review_auto_approve: bool = Field(
        default=False,
        validation_alias="DCT_REVIEW_AUTO_APPROVE",
        description="Enable auto-approval of passing evidence packs.",
    )
    dct_review_auto_approve_verdicts: str = Field(
        default="pass",
        validation_alias="DCT_REVIEW_AUTO_APPROVE_VERDICTS",
        description="Comma-separated verdicts that qualify for auto-approval.",
    )

    # Execution record (DEVOPS-CON-3)
    dct_actor_id: Optional[str] = Field(
        default=None,
        validation_alias="DCT_ACTOR_ID",
        description=(
            "Identity the stdio MCP server acts for (e.g. Claude@codejourney); it "
            "won't start without one. Over HTTP the API key decides instead."
        ),
    )
    dct_authorized_experiments: str = Field(
        default="",
        validation_alias="DCT_AUTHORIZED_EXPERIMENTS",
        description=(
            "Comma-separated experiment IDs (e.g. DEVOPS-CON-7) that intake accepts "
            "as metadata.experiment. Empty = no experimental tasks admitted. Runs of "
            "experimental tasks are never production-eligible (DEVOPS-CON-11)."
        ),
    )
    dct_lease_grace_seconds: int = Field(
        default=300,
        ge=0,
        validation_alias="DCT_LEASE_GRACE_SECONDS",
        description="Seconds added to a task's time budget to form its claim lease.",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: Type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> Tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            file_secret_settings,
            DeprecatedJctSource(settings_cls),
        )

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",  # Ignore extra env vars not defined in Settings
        populate_by_name=True,
    )


# Global settings instance
settings = Settings()


def get_settings() -> Settings:
    """Get application settings.

    Returns the module-level ``settings`` instance. To override in tests,
    patch ``config.settings`` directly.
    """
    return settings


def reset_settings() -> Settings:
    """Force re-creation of settings from current environment.

    Useful when environment variables change after initial import
    (e.g., in MCP server processes).
    """
    global settings
    settings = Settings()
    return settings
