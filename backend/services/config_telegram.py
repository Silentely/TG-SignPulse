"""Telegram API 凭据配置 Mixin（从 config_mixins.py 拆分）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict

from backend.services.config_common import _warn_default_tg_credentials_once
from backend.utils.atomic_io import path_write_lock, write_json_atomic
from tg_signer import security as secret_security


def _read_telegram_config_for_migration(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as file:
            config = json.load(file)
    except FileNotFoundError:
        return {}
    if not isinstance(config, dict):
        raise ValueError("Invalid Telegram configuration")
    return config


def _plaintext_api_hash(config: dict) -> str:
    value = config.get("api_hash")
    cleaned = str(value).strip() if value is not None else ""
    return "" if secret_security.is_encrypted_secret(cleaned) else cleaned


class TelegramConfigMixin:
    """Telegram API 凭据配置。"""

    def _get_telegram_config_file(self) -> Path:
        """获取 Telegram API 配置文件路径"""
        return self.workdir / ".telegram_api.json"

    def get_telegram_config(self) -> Dict:
        """
        获取 Telegram API 配置

        Returns:
            配置字典，包含 api_id, api_hash, is_custom (是否为自定义配置)、
            configured (面板是否写入了配置)、configured_api_id / configured_api_hash
            （面板原始值，可能为单边，供凭据解析器 fail-closed 判定）。
        """
        config_file = self._get_telegram_config_file()

        default_config = {
            "api_id": self.DEFAULT_TG_API_ID,
            "api_hash": self.DEFAULT_TG_API_HASH,
            "is_custom": False,
            "configured": False,
            "configured_api_id": None,
            "configured_api_hash": None,
        }

        config = self._read_json_file(config_file)
        if not isinstance(config, dict):
            _warn_default_tg_credentials_once()
            return default_config

        raw_id = config.get("api_id")
        raw_hash = config.get("api_hash")
        configured_id = str(raw_id).strip() if raw_id not in (None, "") else ""
        configured_hash = str(raw_hash).strip() if raw_hash not in (None, "") else ""
        if secret_security.is_encrypted_secret(configured_hash):
            try:
                configured_hash = (
                    secret_security.decrypt_secret(configured_hash) or ""
                ).strip()
            except secret_security.SecretKeyError:
                raise
            except Exception:
                raise ValueError("Failed to decrypt Telegram api_hash") from None
            if not configured_hash:
                raise ValueError("Decrypted Telegram api_hash is empty")

        # 面板完整配置：直接使用面板值
        if configured_id and configured_hash:
            return {
                "api_id": configured_id,
                "api_hash": configured_hash,
                "is_custom": True,
                "configured": True,
                "configured_api_id": configured_id,
                "configured_api_hash": configured_hash,
            }

        # 面板单边配置：保留原始值并标记 configured，解析器会据此 fail-closed，
        # 绝不把单边面板值与环境变量/内置默认值拼接。
        if configured_id or configured_hash:
            _warn_default_tg_credentials_once()
            return {
                **default_config,
                "configured": True,
                "configured_api_id": configured_id or None,
                "configured_api_hash": configured_hash or None,
            }

        _warn_default_tg_credentials_once()
        return default_config

    def save_telegram_config(self, api_id: str, api_hash: str) -> bool:
        """
        保存 Telegram API 配置

        Args:
            api_id: Telegram API ID
            api_hash: Telegram API Hash

        Returns:
            是否成功保存
        """
        config = {
            "api_id": api_id,
            "api_hash": secret_security.encrypt_secret(
                api_hash.strip() if api_hash is not None else None
            ),
        }

        config_file = self._get_telegram_config_file()

        return self._write_json_file(config_file, config)

    def migrate_telegram_config_secret(self) -> None:
        """原子加密历史 api_hash，保留其余字段及既有密文。"""
        path = self._get_telegram_config_file()
        with path_write_lock(path):
            config = _read_telegram_config_for_migration(path)
            value = _plaintext_api_hash(config)
            if not value:
                return
            config["api_hash"] = secret_security.encrypt_secret(value)
            write_json_atomic(path, config)

    def count_plaintext_telegram_config_secrets(self) -> int:
        path = self._get_telegram_config_file()
        with path_write_lock(path):
            return int(
                bool(_plaintext_api_hash(_read_telegram_config_for_migration(path)))
            )

    def reset_telegram_config(self) -> bool:
        """
        重置 Telegram API 配置（恢复默认）

        Returns:
            是否成功重置
        """
        config_file = self._get_telegram_config_file()

        with path_write_lock(config_file):
            try:
                config_file.unlink(missing_ok=True)
                return True
            except OSError:
                return False
