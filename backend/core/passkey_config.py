from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping
from urllib.parse import urlsplit

from idna import IDNAError, alabel, ulabel
from tldextract import TLDExtract

_DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_NUMERIC_HOST_LABEL = re.compile(r"(?:[0-9]+|0x[0-9a-f]*)")
_PSL = TLDExtract(cache_dir=None, suffix_list_urls=(), include_psl_private_domains=True)


def _valid_domain_label(label: str) -> bool:
    if not _DOMAIN_LABEL.fullmatch(label):
        return False
    if not label.startswith("xn--"):
        return True
    try:
        return alabel(ulabel(label)) == label.encode("ascii")
    except IDNAError:
        return False


def _is_domain(value: str) -> bool:
    labels = value.split(".")
    return value == "localhost" or (
        len(value) <= 253
        and len(labels) >= 2
        and all(_valid_domain_label(label) for label in labels)
        and not _NUMERIC_HOST_LABEL.fullmatch(labels[-1])
        and bool(_PSL(value).domain)
    )


def _is_origin(origin: str, rp_id: str) -> bool:
    try:
        parsed = urlsplit(origin)
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError:
        return False

    if not _is_domain(host) or not (host == rp_id or host.endswith("." + rp_id)):
        return False
    if host != rp_id:
        # PSL 的默认 * 规则将未收录的末级标签视为公共后缀。
        suffix = _PSL(host).suffix or host.rsplit(".", 1)[-1]
        if not rp_id.endswith("." + suffix):
            return False
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and host == "localhost"
    ):
        return False

    default_port = 443 if parsed.scheme == "https" else 80
    authority = host if port in (None, default_port) else f"{host}:{port}"
    # 比较浏览器序列化的 origin，拒绝路径、用户信息、端口别名及控制字符。
    return origin == f"{parsed.scheme}://{authority}" and port != 0


def _positive_int(env: Mapping[str, str], key: str, default: int) -> int:
    try:
        value = int(env.get(key, "").strip() or default)
    except ValueError:
        value = 0
    if not 1 <= value <= 2**32 - 1:
        raise ValueError(f"{key} 必须为 1 至 4294967295 的整数")
    return value


@dataclass(frozen=True)
class PasskeySettings:
    enabled: bool = False
    policy: str = "optional"
    rp_id: str = ""
    origins: tuple[str, ...] = ()
    rp_name: str = "TG-SignPulse"
    challenge_ttl_seconds: int = 120
    timeout_ms: int = 60000
    max_per_user: int = 10

    @classmethod
    def from_environment(cls, env: Mapping[str, str]) -> PasskeySettings:
        enabled = env.get("APP_PASSKEY_ENABLED", "").strip() or "0"
        if enabled == "0":
            return cls()
        if enabled != "1":
            raise ValueError("APP_PASSKEY_ENABLED 必须为 0 或 1")

        policy = env.get("APP_PASSKEY_POLICY", "").strip() or "optional"
        if policy != "optional":
            raise ValueError("APP_PASSKEY_POLICY 目前仅支持 optional")
        rp_id = env.get("APP_PASSKEY_RP_ID", "").strip()
        if not _is_domain(rp_id):
            raise ValueError(
                "APP_PASSKEY_RP_ID 必须为小写注册域名、其子域名或 localhost"
            )

        origins = tuple(
            dict.fromkeys(
                origin.strip()
                for origin in env.get("APP_PASSKEY_ORIGINS", "").split(",")
                if origin.strip()
            )
        )
        if not origins or not all(_is_origin(origin, rp_id) for origin in origins):
            raise ValueError("APP_PASSKEY_ORIGINS 必须为与 RP ID 匹配的浏览器 origin")

        return cls(
            enabled=True,
            policy=policy,
            rp_id=rp_id,
            origins=origins,
            rp_name=env.get("APP_PASSKEY_RP_NAME", "").strip() or "TG-SignPulse",
            challenge_ttl_seconds=_positive_int(
                env, "APP_PASSKEY_CHALLENGE_TTL_SECONDS", 120
            ),
            timeout_ms=_positive_int(env, "APP_PASSKEY_TIMEOUT_MS", 60000),
            max_per_user=_positive_int(env, "APP_PASSKEY_MAX_PER_USER", 10),
        )
