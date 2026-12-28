"""Settings, read once from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    return default if raw is None else raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    database_url: str = "postgresql://gateway:gateway@localhost:5432/gateway"

    # Providers. If an api_key is set the gateway uses it and ignores whatever the
    # client sent; if it is empty the client's own credentials are passed through.
    openai_base_url: str = "https://api.openai.com"
    openai_api_key: str | None = None
    anthropic_base_url: str = "https://api.anthropic.com"
    anthropic_api_key: str | None = None
    gemini_base_url: str = "https://generativelanguage.googleapis.com"
    gemini_api_key: str | None = None
    inject_stream_usage: bool = True        # add stream_options.include_usage to OpenAI streams

    # Upstream HTTP behaviour
    connect_timeout_s: float = 5.0
    read_timeout_s: float = 300.0           # max silence BETWEEN chunks (reasoning models can be quiet)
    max_request_bytes: int = 32 * 1024 * 1024

    # Event pipeline
    queue_size: int = 10_000
    batch_size: int = 200
    flush_interval_s: float = 1.0
    spill_path: str = "spill/usage_events.jsonl"

    # Maintenance
    rollup_interval_s: float = 60.0
    partition_months_ahead: int = 3
    price_refresh_interval_s: float = 300.0

    log_level: str = "INFO"

    # Step 4/5: identity, limits and budgets
    auth_mode: str = "required"             # "required": virtual keys needed | "off": header attribution, no limits
    admin_token: str | None = None          # enables /admin/*; unset = admin API disabled
    key_prefix: str = "gw-"
    key_cache_ttl_s: float = 30.0           # how long a key's settings are cached (= max revoke/limit-change lag)
    budget_refresh_interval_s: float = 15.0
    budget_fail_open: bool = True           # let requests through if the budget store is unreachable
    unpriced_model_policy: str = "allow"    # "block": refuse budgeted requests for models missing from model_prices
    default_rate_limit_rpm: int | None = None
    alert_webhook_url: str | None = None    # optional: POSTed when a budget crosses 80% / 100%
    blocked_log_interval_s: float = 1.0     # at most one logged event per (key, reason) per interval

    @classmethod
    def from_env(cls) -> "Settings":
        d = cls()
        return cls(
            database_url=os.getenv("DATABASE_URL", d.database_url),
            openai_base_url=os.getenv("OPENAI_BASE_URL", d.openai_base_url).rstrip("/"),
            openai_api_key=os.getenv("OPENAI_API_KEY") or None,
            anthropic_base_url=os.getenv("ANTHROPIC_BASE_URL", d.anthropic_base_url).rstrip("/"),
            anthropic_api_key=os.getenv("ANTHROPIC_API_KEY") or None,
            inject_stream_usage=_bool("INJECT_STREAM_USAGE", d.inject_stream_usage),
            gemini_base_url=os.getenv("GEMINI_BASE_URL", d.gemini_base_url).rstrip("/"),
            gemini_api_key=os.getenv("GEMINI_API_KEY") or None,
            connect_timeout_s=float(os.getenv("CONNECT_TIMEOUT_S", d.connect_timeout_s)),
            read_timeout_s=float(os.getenv("READ_TIMEOUT_S", d.read_timeout_s)),
            max_request_bytes=int(os.getenv("MAX_REQUEST_BYTES", d.max_request_bytes)),
            queue_size=int(os.getenv("QUEUE_SIZE", d.queue_size)),
            batch_size=int(os.getenv("BATCH_SIZE", d.batch_size)),
            flush_interval_s=int(os.getenv("FLUSH_INTERVAL_MS", int(d.flush_interval_s * 1000))) / 1000,
            spill_path=os.getenv("SPILL_PATH", d.spill_path),
            rollup_interval_s=float(os.getenv("ROLLUP_INTERVAL_S", d.rollup_interval_s)),
            partition_months_ahead=int(os.getenv("PARTITION_MONTHS_AHEAD", d.partition_months_ahead)),
            price_refresh_interval_s=float(os.getenv("PRICE_REFRESH_INTERVAL_S", d.price_refresh_interval_s)),
            log_level=os.getenv("LOG_LEVEL", d.log_level),
            auth_mode=os.getenv("AUTH_MODE", d.auth_mode).strip().lower(),
            admin_token=os.getenv("ADMIN_TOKEN") or None,
            key_prefix=os.getenv("KEY_PREFIX", d.key_prefix),
            key_cache_ttl_s=float(os.getenv("KEY_CACHE_TTL_S", d.key_cache_ttl_s)),
            budget_refresh_interval_s=float(os.getenv("BUDGET_REFRESH_INTERVAL_S", d.budget_refresh_interval_s)),
            budget_fail_open=_bool("BUDGET_FAIL_OPEN", d.budget_fail_open),
            unpriced_model_policy=os.getenv("UNPRICED_MODEL_POLICY", d.unpriced_model_policy).strip().lower(),
            default_rate_limit_rpm=int(os.environ["DEFAULT_RATE_LIMIT_RPM"]) if os.getenv("DEFAULT_RATE_LIMIT_RPM") else None,
            alert_webhook_url=os.getenv("ALERT_WEBHOOK_URL") or None,
            blocked_log_interval_s=float(os.getenv("BLOCKED_LOG_INTERVAL_S", d.blocked_log_interval_s)),
        )
