from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    DATABASE_URL: str = "postgresql://ledger:ledger@localhost:5432/ledgerdb"
    BASE_CURRENCY: str = "CNY"

    SIGNAL_API_URL: str = "http://signal-cli:8080"
    SIGNAL_PHONE_NUMBER: str = ""

    LOG_LEVEL: str = "INFO"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
