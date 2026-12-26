from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Mapping, Optional

from pydantic import BaseModel, Field

from backend.core.passkey_config import PasskeySettings
from backend.utils.storage import get_initial_data_dir, get_writable_base_dir

if TYPE_CHECKING:
    from tg_signer.security import SecretKeyRing

DEFAULT_DURABLE_RUN_RETENTION_DAYS = 30


def _load_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}

    values: dict[str, str] = {}
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip("'").strip('"')
            if key:
                values[key] = value
    except OSError:
        return {}
    return values


def _merged_env() -> dict[str, str]:
    return {**_load_env_file(Path(".env")), **os.environ}


def _read_env(
    env: Mapping[str, str], *names: str, default: Optional[str] = None
) -> Optional[str]:
    for name in names:
        val = env.get(name)
        if val is not None and str(val).strip():
            return str(val).strip()
    return default


def _read_int_env(env: Mapping[str, str], *names: str, default: int) -> int:
    raw = _read_env(env, *names)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _read_path_env(env: Mapping[str, str], *names: str) -> Optional[Path]:
    raw = _read_env(env, *names)
    if raw is None:
        return None
    return Path(raw).expanduser()


def get_default_secret_key(env: Optional[Mapping[str, str]] = None) -> str:
    from tg_signer.security import resolve_secret_key

    env_map = env or os.environ
    env_secret = _read_env(env_map, "APP_SECRET_KEY")
    if env_secret:
        return env_secret

    data_dir = _read_path_env(env_map, "APP_DATA_DIR")
    base_dir = data_dir or get_initial_data_dir()
    if str(base_dir) == "/data":
        base_dir = get_writable_base_dir()
    return resolve_secret_key(env_map, data_dir=base_dir, create_if_missing=True)


class Settings(BaseModel):
    app_name: str = "TG-SignPulse"
    host: str = "127.0.0.1"
    port: int = 3000
    cors_allow_origins_raw: str = "http://127.0.0.1:3000,http://localhost:3000"
    trusted_proxies_raw: str = "127.0.0.1,::1"
    secret_key: str = Field(default_factory=get_default_secret_key, repr=False)
    jwt_secret_key: Optional[str] = Field(default=None, repr=False, exclude=True)
    access_token_expire_hours: int = 12
    timezone: str = "Asia/Hong_Kong"
    data_dir: Path = Field(default_factory=get_initial_data_dir)
    db_path: Optional[Path] = None
    # 可选完整 SQLAlchemy URL；设置后优先于 sqlite 文件路径（支持 Postgres 等）
    database_url_override: Optional[str] = None
    signer_workdir: Optional[Path] = None
    session_dir: Optional[Path] = None
    logs_dir: Optional[Path] = None
    log_level: str = "INFO"
    enable_api_docs: bool = False
    durable_run_retention_days: int = DEFAULT_DURABLE_RUN_RETENTION_DAYS
    passkey: PasskeySettings = Field(default_factory=PasskeySettings)

    @classmethod
    def from_environment(cls, *, offline: bool = False) -> "Settings":
        from tg_signer.security import SECRET_KEY_FILENAME, get_secret_keyring

        env = _merged_env()
        data_dir = _read_path_env(env, "APP_DATA_DIR") or get_initial_data_dir()
        if offline:
            # 离线检查不得触发首次启动引导、权限修复或目录可写性探测。
            if not data_dir.is_dir():
                raise FileNotFoundError("APP_DATA_DIR")
            secret_key = (
                _read_env(env, "APP_SECRET_KEY")
                or (data_dir / SECRET_KEY_FILENAME).read_text(encoding="utf-8").strip()
            )
        else:
            secret_key = get_default_secret_key(env)
        get_secret_keyring(secret_key, env=env)

        def storage_path(name: str, default: str) -> Optional[Path]:
            return _read_path_env(env, name) or (
                data_dir / default if offline else None
            )

        retention_days = _read_int_env(
            env,
            "APP_DURABLE_RUN_RETENTION_DAYS",
            default=DEFAULT_DURABLE_RUN_RETENTION_DAYS,
        )
        return cls(
            passkey=PasskeySettings.from_environment(env),
            app_name=_read_env(env, "APP_APP_NAME", "APP_NAME", default="TG-SignPulse"),
            host=_read_env(env, "APP_HOST", default="127.0.0.1"),
            port=_read_int_env(env, "APP_PORT", default=3000),
            cors_allow_origins_raw=_read_env(
                env,
                "APP_CORS_ALLOW_ORIGINS",
                default="http://127.0.0.1:3000,http://localhost:3000",
            ),
            trusted_proxies_raw=_read_env(
                env,
                "APP_TRUSTED_PROXIES",
                "TRUSTED_PROXIES",
                default="127.0.0.1,::1",
            ),
            secret_key=secret_key,
            jwt_secret_key=_read_env(env, "APP_JWT_SECRET_KEY"),
            access_token_expire_hours=_read_int_env(
                env,
                "APP_ACCESS_TOKEN_EXPIRE_HOURS",
                default=12,
            ),
            timezone=_read_env(env, "TZ", "APP_TIMEZONE", default="Asia/Hong_Kong"),
            data_dir=data_dir,
            db_path=storage_path("APP_DB_PATH", "db.sqlite"),
            database_url_override=_read_env(
                env, "APP_DATABASE_URL", "DATABASE_URL", default=None
            ),
            signer_workdir=storage_path("APP_SIGNER_WORKDIR", ".signer"),
            session_dir=storage_path("APP_SESSION_DIR", "sessions"),
            logs_dir=_read_path_env(env, "APP_LOGS_DIR"),
            log_level=_read_env(env, "LOG_LEVEL", "APP_LOG_LEVEL", default="INFO"),
            enable_api_docs=_read_env(env, "ENABLE_API_DOCS", default="").lower()
            in ("1", "true", "yes", "on"),
            durable_run_retention_days=retention_days
            if retention_days > 0
            else DEFAULT_DURABLE_RUN_RETENTION_DAYS,
        )

    @property
    def data_keyring(self) -> "SecretKeyRing":
        """后端与离线工具均从服务配置解析，独立于 signer CLI 的默认提供者。"""
        from tg_signer.security import get_secret_keyring

        return get_secret_keyring(self.secret_key, env=_merged_env())

    @property
    def jwt_signing_key(self) -> str:
        return self.jwt_secret_key or self.secret_key

    @property
    def database_url(self) -> str:
        if self.database_url_override:
            return str(self.database_url_override).strip()
        return f"sqlite:///{self.resolve_db_path()}?check_same_thread=False"

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    def resolve_db_path(self) -> Path:
        return self.db_path or self.resolve_base_dir() / "db.sqlite"

    def resolve_workdir(self) -> Path:
        return self.signer_workdir or self.resolve_base_dir() / ".signer"

    def resolve_session_dir(self) -> Path:
        return self.session_dir or self.resolve_base_dir() / "sessions"

    def resolve_logs_dir(self) -> Path:
        return self.logs_dir or self.resolve_base_dir() / "logs"

    def resolve_base_dir(self) -> Path:
        if self.data_dir and str(self.data_dir) != "/data":
            return self.data_dir
        return get_writable_base_dir()

    @property
    def cors_allow_origins(self) -> list[str]:
        raw_items = [
            item.strip().strip("'").strip('"')
            for item in str(self.cors_allow_origins_raw or "").split(",")
            if item.strip()
        ]
        origins: list[str] = []
        for item in raw_items:
            cleaned = item.rstrip("/") if item != "*" and "://" in item else item
            if cleaned and cleaned not in origins:
                origins.append(cleaned)
        return origins or ["http://127.0.0.1:3000", "http://localhost:3000"]

    @property
    def trusted_proxies(self) -> list[str]:
        proxies: list[str] = []
        for item in str(self.trusted_proxies_raw or "").split(","):
            cleaned = item.strip().strip("'").strip('"')
            if cleaned and cleaned not in proxies:
                proxies.append(cleaned)
        return proxies


@lru_cache()
def get_settings() -> Settings:
    return Settings.from_environment()


# 向引擎注册默认密钥提供者：引擎加密模块不再反向依赖 backend
def _register_secret_provider() -> None:
    from tg_signer.security import register_secret_key_provider

    register_secret_key_provider(
        lambda: get_default_secret_key(_merged_env()), env_provider=_merged_env
    )


_register_secret_provider()
