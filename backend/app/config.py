from functools import lru_cache
from typing import List

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="APP_", env_file=".env", extra="ignore")

    secret_key: str = Field(default="dev-insecure-change-me")
    encryption_key: str = Field(default="")  # Fernet key, base64
    db_url: str = Field(default="sqlite+aiosqlite:////data/app.db")
    cors_origins: str = Field(default="http://localhost:5173")

    admin_username: str = Field(default="admin")
    admin_password: str = Field(default="")

    jwt_alg: str = Field(default="HS256")
    jwt_expires_minutes: int = Field(default=480)

    log_level: str = Field(default="INFO")

    tls_cert_dir: str = Field(default="/data/certs")
    frontend_container: str = Field(default="pps-frontend")
    docker_socket: str = Field(default="/var/run/docker.sock")

    # Background inventory refresh cadence. Set to 0 to disable. Default
    # is 600s (10 min) so deleted VMs and Pure snapshots stay reflected
    # in remembered_vms/vm_disk_sightings without an operator clicking
    # Refresh.
    inventory_refresh_seconds: int = Field(default=600)

    @property
    def cors_origin_list(self) -> List[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
