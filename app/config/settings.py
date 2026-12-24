from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    DATABASE_URL: str
    APP_NAME: str = "Data Pet"
    # Security
    JWT_SECRET_KEY: str
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 480
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # Cookies
    COOKIE_ACCESS_NAME: str = "access_token"
    COOKIE_REFRESH_NAME: str = "refresh_token"
    COOKIE_SECURE: bool = True
    COOKIE_SAMESITE: str = "none"
    CEP_BASE_URL: str

    # Pagar.me
    PAGARME_SECRET_KEY: str = ""
    PAGARME_PUBLIC_KEY: str = ""
    PAGARME_WEBHOOK_SECRET: str = ""

    # Billing & Free Trial (default 30 dias, configurável via ENV para 60, 90, etc.)
    DEFAULT_TRIAL_DAYS: int = 30

    # Email (Resend)
    RESEND_KEY: str = ""
    DEFAULT_FROM_EMAIL: str = "onboarding@resend.dev"
    ADMIN_EMAIL: str = ""

    # CORS — comma-separated list of allowed origins
    # Ex: "https://meuapp.vercel.app,https://www.meuapp.com"
    ALLOWED_ORIGINS: str = "http://localhost:5173,http://127.0.0.1:5173"

    # Set to "production" to disable SQL echo
    ENVIRONMENT: str = "development"
    SENTRY_DSN: str = ""

    # Rate limiting — increase for load testing: LOGIN_RATE_LIMIT=500/minute
    LOGIN_RATE_LIMIT: str = "100000/minute"

    # Google Cloud Storage
    GCP_PROJECT_ID: str = ""
    GCP_CLIENT_EMAIL: str = ""
    GCP_PRIVATE_KEY: str = ""
    GCS_BUCKET_NAME: str = ""

    # WhatsApp Config
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_sandbox_mode: bool = True
    whatsapp_sandbox_number: str = ""
    whatsapp_template_appointment: str = "lembrete_24h"
    whatsapp_webhook_verify_token: str = ""
    whatsapp_cron_secret: str = ""
    whatsapp_reminder_hours_ahead: float = 24.0
    whatsapp_api_version: str = "v21.0"
    whatsapp_max_retries: int = 3
    whatsapp_auto_reply_enabled: bool = False
    app_access_token: str = ""

    # Fiscal / NFC-e (Focus NFe & Mock)
    FISCAL_PROVIDER: str = "mock"  # "mock" | "focus_nfe"
    FISCAL_ENVIRONMENT: str = "homologacao"  # "homologacao" | "producao"
    FOCUS_NFE_RESELLER_TOKEN: str = ""
    FOCUS_NFE_WEBHOOK_SECRET: str = ""
    FISCAL_ENCRYPTION_KEY: str = ""
    FISCAL_HTTP_TIMEOUT_SECONDS: float = 25.0
    FISCAL_CRON_SECRET: str = ""

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()

