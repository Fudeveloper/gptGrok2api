"""Environment-only configuration for the service entry point."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@dataclass(frozen=True, slots=True)
class Settings:
    host: str = "0.0.0.0"
    port: int = 8000
    proxy: str | None = None
    proxy_region: str | None = None
    impersonate: str = "chrome150"
    timeout: float = 30.0
    verify_tls: bool = True
    db_path: str = "/app/data/st2at.db"
    mihomo_api: str = "http://mihomo:9090"
    mihomo_group: str = "REGISTER-ALL"
    mihomo_secret: str = ""
    admin_password: str = ""
    enable_scheduler: bool = True

    @classmethod
    def from_env(cls) -> Settings:
        proxy = os.getenv("ST2AT_PROXY", "").strip() or None
        proxy_region = os.getenv("ST2AT_PROXY_REGION", "").strip().upper() or None
        return cls(
            host=os.getenv("ST2AT_HOST", "0.0.0.0"),
            port=int(os.getenv("ST2AT_PORT", "8000")),
            proxy=proxy,
            proxy_region=proxy_region,
            impersonate=os.getenv("ST2AT_IMPERSONATE", "chrome150"),
            timeout=_env_float("ST2AT_TIMEOUT", 30.0),
            verify_tls=_env_bool("ST2AT_VERIFY_TLS", True),
            db_path=os.getenv("ST2AT_DB_PATH", "/app/data/st2at.db").strip() or "/app/data/st2at.db",
            mihomo_api=os.getenv("ST2AT_MIHOMO_API", "http://mihomo:9090").strip() or "http://mihomo:9090",
            mihomo_group=os.getenv("ST2AT_MIHOMO_GROUP", "REGISTER-ALL").strip() or "REGISTER-ALL",
            mihomo_secret=os.getenv("ST2AT_MIHOMO_SECRET", "").strip(),
            admin_password=os.getenv("ST2AT_ADMIN_PASSWORD", "").strip(),
            enable_scheduler=_env_bool("ST2AT_ENABLE_SCHEDULER", True),
        )

    def client_kwargs(self) -> dict[str, object]:
        return {
            "proxy": self.proxy,
            "proxy_region": self.proxy_region,
            "impersonate": self.impersonate,
            "timeout": self.timeout,
            "verify_tls": self.verify_tls,
        }
