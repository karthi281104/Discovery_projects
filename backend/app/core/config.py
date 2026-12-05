from pathlib import Path
from urllib.parse import urlsplit
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent.parent


class Settings(BaseSettings):
    app_name: str = "Tamil Event Discovery API"
    app_env: str = "development"
    api_v1_prefix: str = "/api/v1"
    database_url: str = f"sqlite:///{BASE_DIR / 'event_discovery.db'}"
    cors_origins: str = ""
    secret_key: str = "change-me-in-production"
    access_token_expire_minutes: int = 60
    admin_email: str = "admin@example.com"
    admin_password: str = "change-me"

    # Discovery worker settings (standalone worker runs scheduling; embedded API scheduler off by default)
    discovery_enabled: bool = True
    discovery_interval_minutes: int = 60
    embedded_worker_enabled: bool = False
    embedded_worker_interval_minutes: int = 15
    discovery_request_timeout: float = 15.0
    discovery_max_pages_per_source: int = 10
    discovery_max_concurrent_sources: int = 3
    discovery_user_agent: str = "TamilEventDiscoveryBot/1.0 (+https://github.com/karthi281104/Discovery_projects)"
    discovery_search_enabled: bool = False
    discovery_search_url: str = ""
    discovery_search_interval_minutes: int = 360
    discovery_search_max_queries: int = 12
    discovery_search_results_per_query: int = 10
    discovery_search_languages: str = "en,ta"
    searxng_url: str = "http://localhost:8080"
    searxng_base_url: str = "http://localhost:8080"
    ollama_host: str = "http://localhost:11434"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:7b-instruct"

    # JWT / Admin authentication hardening
    jwt_issuer: str = "tamil-event-discovery-api"
    jwt_audience: str = "tamil-event-discovery-admin"
    jwt_previous_secret_keys: str = ""
    login_rate_limit_max_attempts: int = 5
    login_rate_limit_base_seconds: int = 15
    login_rate_limit_max_backoff_seconds: int = 900

    model_config = SettingsConfigDict(env_file=(".env", "../.env"), extra="ignore")

    @property
    def allowed_origins(self) -> list[str]:
        origins = [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]
        if not origins and self.app_env.lower() != "production":
            return ["http://localhost:5173"]
        return origins

    @property
    def effective_search_url(self) -> str:
        """Resolve configured SearXNG base URL preferring explicit DISCOVERY_SEARCH_URL."""
        for candidate in (self.discovery_search_url, self.searxng_url, self.searxng_base_url):
            if candidate and candidate.strip():
                return candidate.strip().rstrip("/")
        return ""

    @model_validator(mode="after")
    def validate_production_security(self) -> "Settings":
        if self.discovery_search_enabled:
            search_url = self.effective_search_url
            if not search_url or not (search_url.startswith("http://") or search_url.startswith("https://")):
                raise ValueError(
                    "When DISCOVERY_SEARCH_ENABLED=true, DISCOVERY_SEARCH_URL or SEARXNG_URL must be a valid http(s):// URL."
                )
            if self.discovery_search_max_queries < 1:
                raise ValueError("DISCOVERY_SEARCH_MAX_QUERIES must be >= 1.")
            if self.discovery_search_results_per_query < 1:
                raise ValueError("DISCOVERY_SEARCH_RESULTS_PER_QUERY must be >= 1.")
            if self.discovery_search_interval_minutes < 1:
                raise ValueError("DISCOVERY_SEARCH_INTERVAL_MINUTES must be >= 1.")
            if not [lang.strip() for lang in self.discovery_search_languages.split(",") if lang.strip()]:
                raise ValueError("DISCOVERY_SEARCH_LANGUAGES must list at least one language code.")
            if self.app_env.lower() == "production":
                parsed_search = urlsplit(search_url)
                search_host = (parsed_search.hostname or "").lower()
                if search_host in {"localhost", "127.0.0.1", "::1"}:
                    raise ValueError(
                        "In production with DISCOVERY_SEARCH_ENABLED=true, DISCOVERY_SEARCH_URL / SEARXNG_URL must not point to localhost."
                    )

        if self.app_env.lower() == "production":
            unsafe_secrets = {
                "change-me-in-production",
                "replace-with-a-long-random-secret",
                "secret",
                "changeme",
                "secret_key",
            }
            if self.secret_key in unsafe_secrets or len(self.secret_key) < 32:
                raise ValueError(
                    "In production, SECRET_KEY must be set to a secure string with at least 32 characters."
                )

            unsafe_passwords = {"change-me", "admin", "password", "12345678", "admin123", "change_me_local_only"}
            if self.admin_password in unsafe_passwords or len(self.admin_password) < 8:
                raise ValueError(
                    "In production, ADMIN_PASSWORD must be explicitly configured with at least 8 characters."
                )

            if self.database_url.startswith("sqlite"):
                raise ValueError(
                    "In production, DATABASE_URL must configure a PostgreSQL database, not SQLite."
                )

            parsed_db = urlsplit(self.database_url)
            db_password = (parsed_db.password or "").strip()
            unsafe_db_passwords = unsafe_passwords | {"postgres", "event_discovery"}
            if not db_password or db_password in unsafe_db_passwords:
                raise ValueError(
                    "In production, DATABASE_URL must use a strong non-default database password."
                )

            if "*" in self.cors_origins:
                raise ValueError(
                    "In production, CORS_ORIGINS cannot contain wildcard '*'."
                )
        return self


settings = Settings()
