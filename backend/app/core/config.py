from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    DATABASE_URL: str = "postgresql://ledger:ledger@localhost:5432/ledgerdb"
    BASE_CURRENCY: str = "HKD"

    SIGNAL_API_URL: str = "http://signal-cli:8080"
    SIGNAL_PHONE_NUMBER: str = ""

    # Signal webhook receiver (/api/v1/webhook/signal). Off by default —
    # the public-internet deployment no longer runs signal-cli. Enable only
    # when the backend is reachable solely from the internal docker network.
    ENABLE_SIGNAL_WEBHOOK: bool = False

    LLM_API_URL: str = "http://10.6.88.13:8003/v1"
    LLM_API_KEY: str = ""   # online token APIs; empty = no auth (local vLLM)
    LLM_MODEL: str = ""     # model name for the Signal webhook fallback path

    LOG_LEVEL: str = "INFO"

    # HMAC signing key for auth tokens (set in .env; random fallback = tokens die on restart)
    SECRET_KEY: str = ""

    # Brute-force guard: max /auth/login + /auth/register requests per client
    # IP per minute (shared sliding window, in-process).
    AUTH_RATE_LIMIT_PER_MIN: int = 10

    # Invite code required by /auth/register (public deployment). Empty =
    # registration closed entirely — no code can match.
    REGISTER_INVITE_CODE: str = ""

    # Comma-separated extra origins allowed to call the API (CORS). Empty =
    # same-origin only — the vite dev proxy and the nginx/caddy deployments
    # are all same-origin, so normally leave empty.
    ALLOWED_ORIGINS: str = ""

    # Root dir for txn image attachments — keep OUTSIDE the repo (git/docker
    # build would otherwise swallow the blobs). One dumb directory tree; the
    # DB holds all metadata. Backup = pg_dump + rsync this dir.
    ATTACHMENT_DIR: str = "~/gitlocal/ledgermind-data/attachments"

    # Chat image uploads — empty keeps the legacy in-repo backend/uploads dir;
    # cloud sets it to a bind mount (same pattern as ATTACHMENT_DIR)
    UPLOAD_DIR: str = ""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
