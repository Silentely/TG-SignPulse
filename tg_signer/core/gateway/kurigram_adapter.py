"""KurigramAdapter wrapping existing tg_signer/core/client.py without re-implementing it."""

from __future__ import annotations

import hashlib
import json
import pathlib
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Union

from tg_signer.core import client as core_client


@dataclass(frozen=True)
class AccountClientSpec:
    """Immutable specification of a Telegram account client configuration."""

    account_name: str
    workdir: Union[str, pathlib.Path] = "."
    in_memory: bool = False
    # 会话字符串 / API Hash / 代理可能内嵌凭据：默认 repr 不得打印明文。
    session_string: Optional[str] = field(default=None, repr=False)
    proxy: Optional[Dict[str, Any]] = field(default=None, repr=False)
    api_id: Optional[int] = None
    api_hash: Optional[str] = field(default=None, repr=False)
    device_model: Optional[str] = None
    system_version: Optional[str] = None
    app_version: Optional[str] = None
    lang_code: Optional[str] = None
    system_lang_code: Optional[str] = None
    no_updates: Optional[bool] = None
    extra_kwargs: Dict[str, Any] = field(default_factory=dict)

    def config_fingerprint(self) -> str:
        """Compute deterministic fingerprint covering credentials, proxy, device, and mode.

        Explicitly keeps ``in_memory=True`` (execution mode) and ``in_memory=False``
        (monitor/file mode) separated until UpdateDispatcher unifies handlers in Batch 4b.
        """
        payload = {
            "account_name": self.account_name,
            "workdir": str(pathlib.Path(self.workdir).resolve()),
            "in_memory": self.in_memory,
            "has_session_string": bool(self.session_string),
            "session_string_hash": (
                hashlib.sha256(self.session_string.encode("utf-8")).hexdigest()[:16]
                if self.session_string
                else ""
            ),
            "api_id": self.api_id,
            "api_hash_fp": (
                hashlib.sha256(str(self.api_hash).encode("utf-8")).hexdigest()[:16]
                if self.api_hash
                else ""
            ),
            "proxy": self.proxy,
            "device_model": self.device_model,
            "system_version": self.system_version,
            "app_version": self.app_version,
            "lang_code": self.lang_code,
            "system_lang_code": self.system_lang_code,
            # 注意：no_updates 是客户端构造选项，不是 Actor 身份的一部分。
            # 监听（no_updates=False）与签到任务（常为 True）可能共享同一个
            # 引用计数客户端；若纳入指纹会导致两侧反复重建 Actor、互踢绑定。
        }
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


class KurigramAdapter:
    """Thin adapter delegating client creation/teardown to existing tg_signer.core.client."""

    def create_client(self, spec: AccountClientSpec) -> Any:
        kwargs = dict(spec.extra_kwargs)
        if spec.no_updates is not None:
            kwargs["no_updates"] = spec.no_updates
        return core_client.get_client(
            name=spec.account_name,
            proxy=spec.proxy,
            workdir=spec.workdir,
            session_string=spec.session_string,
            in_memory=spec.in_memory,
            api_id=spec.api_id,
            api_hash=spec.api_hash,
            device_model=spec.device_model,
            system_version=spec.system_version,
            app_version=spec.app_version,
            lang_code=spec.lang_code,
            system_lang_code=spec.system_lang_code,
            **kwargs,
        )

    async def close_client(
        self, account_name: str, workdir: Union[str, pathlib.Path] = "."
    ) -> None:
        await core_client.close_client_by_name(account_name, workdir=workdir)

    def invalidate_cache(self, key: str) -> None:
        core_client.invalidate_cached_client(key)

    def is_active(
        self, account_name: str, workdir: Union[str, pathlib.Path] = "."
    ) -> bool:
        return core_client.is_account_client_active(account_name, workdir=workdir)

    def refcount(self, key: str) -> int:
        return core_client.get_client_refcount(key)
