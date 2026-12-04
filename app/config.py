from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_environment: str = "development"
    bootstrap_enabled: bool = True
    session_cookie_secure: bool = False
    jwt_secret: str = "development-only-change-me"
    credential_encryption_key: str = ""
    database_url: str = "mysql+pymysql://root:@127.0.0.1:3306/tradding?charset=utf8mb4"
    access_token_minutes: int = 60
    estimated_fee_rate: float = 0.001
    bootstrap_email: str = "demo@local.test"
    bootstrap_password: str = "DemoTrading123!"
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
