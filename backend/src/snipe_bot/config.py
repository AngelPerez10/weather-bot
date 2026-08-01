from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SNIPE_", env_file=".env", extra="ignore")

    bank_usd: float = 1000.0
    order_usd: float = 25.0
    min_ask: float = 0.98
    max_deploy_usd: float = 400.0
    min_order_usd: float = 5.0
    poll_sec: float = 3.0
    fee_bps: float = 0.0
    state_path: Path = Path("data/paper_state.json")
    host: str = "0.0.0.0"
    port: int = 8787
    gamma_url: str = "https://gamma-api.polymarket.com"
    clob_url: str = "https://clob.polymarket.com"


def get_settings() -> Settings:
    return Settings()
