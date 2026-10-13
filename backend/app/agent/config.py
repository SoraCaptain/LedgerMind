"""Agent configuration via environment variables, with sensible defaults."""

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AgentSettings(BaseSettings):
    # LLM (any OpenAI-compatible endpoint: local vLLM or online token API)
    llm_api_url: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""  # empty → "dummy" (local vLLM); set for online APIs
    llm_disable_thinking: bool = False  # vLLM/Qwen3: skip reasoning tokens (16s → 1s)
    embed_api_url: str = "http://10.6.88.13:8001/v1/embeddings"
    model_name: str = "deepseek-flash"
    llm_request_timeout: int = 120

    # Vision (AIDI servers)
    cv_server: str = "http://10.6.88.52:8200"
    vlm_server: str = "https://api.deepseek.com/v1"  # OpenAI-style base URL incl. /v1
    vlm_model: str = "deepseek-flash"
    cv_timeout: int = 60
    vlm_timeout: int = 120

    # OCR backend: "vllm" routes OCR through a vision-capable OpenAI-compatible
    # endpoint; "cv" keeps the original PaddleOCR AIDI server (cv_server).
    # ocr_api_url / ocr_api_key default to the agent's llm_api_url /
    # llm_api_key, but MUST point elsewhere when the chat and vision
    # endpoints differ.
    ocr_backend: str = "vllm"  # vllm | cv
    ocr_api_url: str = ""      # empty → llm_api_url
    ocr_api_key: str = ""      # empty → llm_api_key ("dummy" if both empty)
    ocr_model: str = ""        # empty → model_name
    ocr_timeout: int = 120
    # vLLM-only OCR kwarg (skip Qwen3-style reasoning tokens); hosted
    # OpenAI-compatible APIs (DeepSeek) reject unknown params — opt in via
    # OCR_SKIP_THINKING=1 only when OCR runs on a local thinking vLLM.
    ocr_skip_thinking: bool = False

    # Tool execution
    tool_execution_mode: str = "hybrid"       # mcp_only | native_only | hybrid
    vision_source: str = "mcp"                # mcp | native
    enable_skills: bool = True
    enable_md_skills: bool = False
    md_skills_dir: str = "app/agent/skills/md_skills"

    # Memory
    habit_lookback_days: int = 90
    habit_cache_ttl_sec: int = 300

    # Statement reconcile (monthly PDF) — buffers per STATEMENT_RECONCILE_DESIGN §8
    reconcile_max_pages: int = 12
    reconcile_max_entries: int = 100
    reconcile_date_buffer_days: int = 2
    reconcile_post_date_buffer_days: int = 5

    # Ledger import (CSV/Excel) — per LEDGER_IMPORT_DESIGN §10
    import_max_rows: int = 5000          # parse cap, beyond = truncated
    import_detail_limit: int = 50         # report missing detail cap
    import_chunk_trigger_rows: int = 500  # above → chunked walk (P6)
    merchant_fuzzy_threshold: float = 0.6
    # wall-clock timezone of imported bills / statements (source app's device
    # tz); ingest converts to naive UTC per the txn_date storage convention
    user_timezone: str = "Asia/Hong_Kong"

    @field_validator("user_timezone")
    @classmethod
    def _valid_tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ValueError(f"Unknown USER_TIMEZONE: {v!r}") from e
        return v

    # Graph
    pending_interrupt_ttl_min: int = 10
    file_recover_window_h: int = 24      # bare parse_statement may re-offer the latest upload inside this window

    # Analyst tool loop
    analyst_max_tool_rounds: int = Field(8, gt=0)

    # Observability
    enable_langfuse: bool = False
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = ""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="")


settings = AgentSettings()
