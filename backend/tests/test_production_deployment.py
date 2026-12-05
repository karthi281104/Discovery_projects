from __future__ import annotations

from pathlib import Path
import pytest
import yaml

from app.core.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = REPO_ROOT / "docker-compose.yml"
BACKEND_DOCKERFILE = REPO_ROOT / "backend" / "Dockerfile"
FRONTEND_DOCKERFILE = REPO_ROOT / "frontend" / "Dockerfile"
FRONTEND_NGINX = REPO_ROOT / "frontend" / "nginx.conf"
PROXY_DOCKERFILE = REPO_ROOT / "proxy" / "Dockerfile"
PROXY_NGINX = REPO_ROOT / "proxy" / "nginx.conf"
PROXY_ENTRYPOINT = REPO_ROOT / "proxy" / "docker-entrypoint-tls.sh"


def _load_compose() -> dict:
    return yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))


def test_frontend_dockerfile_is_multistage_non_root_nginx():
    content = FRONTEND_DOCKERFILE.read_text(encoding="utf-8")
    assert "npm run dev" not in content
    assert "5173" not in content
    assert "AS builder" in content
    assert "npm run build" in content
    assert "nginx/nginx-unprivileged:" in content
    assert ":latest" not in content
    assert "COPY --chown=101:101 --from=builder /app/dist /usr/share/nginx/html" in content
    assert "USER 101" in content
    assert "HEALTHCHECK" in content
    assert "nginx" in content

    nginx_conf = FRONTEND_NGINX.read_text(encoding="utf-8")
    assert "try_files $uri $uri/ /index.html;" in nginx_conf
    assert "server_tokens off;" in nginx_conf
    assert "/healthz" in nginx_conf


def test_proxy_terminates_https_for_frontend_and_api():
    proxy_df = PROXY_DOCKERFILE.read_text(encoding="utf-8")
    assert "nginx/nginx-unprivileged:" in proxy_df
    assert ":latest" not in proxy_df
    assert "USER 101" in proxy_df
    assert "HEALTHCHECK" in proxy_df

    proxy_conf = PROXY_NGINX.read_text(encoding="utf-8")
    assert "listen 8443 ssl;" in proxy_conf
    assert "proxy_pass http://api:8000;" in proxy_conf
    assert "proxy_pass http://web:8080;" in proxy_conf
    assert "TLSv1.2 TLSv1.3" in proxy_conf
    assert "Strict-Transport-Security" in proxy_conf

    entrypoint = PROXY_ENTRYPOINT.read_text(encoding="utf-8")
    assert "openssl req -x509" in entrypoint


def test_compose_only_exposes_https_proxy_and_keeps_internal_services_isolated():
    compose = _load_compose()
    services = compose["services"]
    networks = compose["networks"]

    # Only proxy has public port mappings (HTTPS 443 -> 8443)
    for name, svc in services.items():
        if name == "proxy":
            assert svc.get("ports") == ["${HTTPS_PORT:-443}:8443"]
        else:
            assert "ports" not in svc, f"Internal service '{name}' must not publish host ports"

    # Internal networks
    assert networks["backend_internal"]["internal"] is True
    assert networks["app_proxy"]["internal"] is True

    # Database and Ollama must reside only on internal network(s)
    assert services["db"]["networks"] == ["backend_internal"]
    assert services["ollama"]["networks"] == ["backend_internal"]
    assert "edge_public" not in services["api"]["networks"]
    assert "edge_public" not in services["web"]["networks"]
    assert "edge_public" not in services["worker"]["networks"]
    assert "edge_public" not in services["searxng"]["networks"]


def test_compose_pins_all_images_and_requires_secrets_without_weak_fallbacks():
    raw_text = COMPOSE_FILE.read_text(encoding="utf-8")
    assert ":latest" not in raw_text
    assert "change_me_local_only" not in raw_text
    assert "replace-with-a-long-random-secret" not in raw_text
    assert "http://localhost:5173" not in raw_text
    assert "npm run dev" not in raw_text

    compose = _load_compose()
    services = compose["services"]
    for name in ("db", "searxng", "ollama"):
        image = services[name]["image"]
        assert ":" in image and not image.endswith(":latest")

    # Required secrets must fail Compose interpolation if omitted
    api_env = services["api"]["environment"]
    assert "POSTGRES_PASSWORD must be set" in api_env["DATABASE_URL"]
    assert "SECRET_KEY must be set" in api_env["SECRET_KEY"]
    assert "ADMIN_PASSWORD must be set" in api_env["ADMIN_PASSWORD"]
    assert "CORS_ORIGINS must be set" in api_env["CORS_ORIGINS"]


def test_compose_runs_non_root_with_healthchecks_limits_restart_and_persistence():
    compose = _load_compose()
    services = compose["services"]

    for name in ("migrate", "api", "worker", "web", "proxy"):
        user_val = str(services[name].get("user", ""))
        assert user_val and not user_val.startswith("0"), f"Service '{name}' must run non-root"

    for name, svc in services.items():
        if name == "migrate":
            assert svc["restart"] == "no"
        else:
            assert svc["restart"] == "unless-stopped", f"Service '{name}' must define restart policy"
            assert "healthcheck" in svc, f"Service '{name}' must define healthcheck"
        limits = svc["deploy"]["resources"]["limits"]
        assert "cpus" in limits and "memory" in limits

    # Persistence volumes survive restarts
    assert "postgres_data:/var/lib/postgresql/data" in services["db"]["volumes"]
    assert "ollama_data:/root/.ollama" in services["ollama"]["volumes"]
    assert "postgres_data" in compose["volumes"]
    assert "ollama_data" in compose["volumes"]


def test_migrations_are_separated_from_api_startup():
    backend_df = BACKEND_DOCKERFILE.read_text(encoding="utf-8")
    assert ":latest" not in backend_df
    assert "USER 10001:10001" in backend_df
    assert "alembic upgrade" not in backend_df
    assert "seed.py" not in backend_df.splitlines()[-1]
    assert 'CMD ["uvicorn", "app.main:app"' in backend_df

    compose = _load_compose()
    services = compose["services"]
    assert "alembic upgrade head" in " ".join(services["migrate"]["command"])
    assert services["api"]["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
    assert services["worker"]["depends_on"]["migrate"]["condition"] == "service_completed_successfully"


def test_production_settings_reject_weak_db_passwords_wildcards_and_localhost_cors():
    with pytest.raises(ValueError, match="DATABASE_URL"):
        Settings(
            app_env="production",
            secret_key="x" * 40,
            admin_password="StrongAdminPassword!99",
            database_url="postgresql+psycopg://event_discovery:change_me_local_only@db:5432/event_discovery",
            cors_origins="https://events.example.com",
        )

    with pytest.raises(ValueError, match="CORS_ORIGINS"):
        Settings(
            app_env="production",
            secret_key="x" * 40,
            admin_password="StrongAdminPassword!99",
            database_url="postgresql+psycopg://event_discovery:StrongDbPass99!@db:5432/event_discovery",
            cors_origins="*",
        )

    prod_no_cors = Settings(
        app_env="production",
        secret_key="x" * 40,
        admin_password="StrongAdminPassword!99",
        database_url="postgresql+psycopg://event_discovery:StrongDbPass99!@db:5432/event_discovery",
        discovery_search_enabled=False,
    )
    assert prod_no_cors.allowed_origins == []

    prod_valid = Settings(
        app_env="production",
        secret_key="x" * 40,
        admin_password="StrongAdminPassword!99",
        database_url="postgresql+psycopg://event_discovery:StrongDbPass99!@db:5432/event_discovery",
        cors_origins="https://events.tamilnadu.example, https://admin.tamilnadu.example",
        discovery_search_enabled=False,
    )
    assert prod_valid.allowed_origins == [
        "https://events.tamilnadu.example",
        "https://admin.tamilnadu.example",
    ]

