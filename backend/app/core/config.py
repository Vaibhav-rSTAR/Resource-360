from datetime import date
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    database_url: str = "postgresql+psycopg://resource360:resource360@localhost:5432/resource360"
    jwt_secret: str = "CHANGE_ME_IN_ENVIRONMENT"
    access_token_minutes: int = 60
    cors_origins: str = "http://localhost:5173"
    # Planning horizon: the single source of truth for every weekly view and allocation write
    # (see app/services/planning_horizon.py). Override with PLANNING_HORIZON_START / PLANNING_HORIZON_END.
    planning_horizon_start: date = date(2026, 1, 5)   # first week of the imported plan (workbook column K)
    planning_horizon_end: date = date(2027, 12, 31)   # the last weekly period must cover this date
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

settings = Settings()
