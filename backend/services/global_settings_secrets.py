"""全局设置敏感字段的落盘加密/读取解密。

复用 ``tg_signer.security`` 的 Fernet 工具（``fernet:`` 前缀），
在持久化层与业务层之间隔离：
- 读：磁盘密文 → 内存明文（通知/WebDAV/Bot 等调用方直接使用明文）
- 写：内存明文 → 磁盘密文（不把明文或二次加密值写回磁盘）
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Mapping, Set, Tuple

from tg_signer import security as secret_security

_logger = logging.getLogger("backend.config")

# `.global_settings.json` 中按敏感凭据处理的顶层字段。
# 新增通知 Webhook、Bot Token、WebDAV 密码或可能内嵌凭据的 URL 时须同步登记。
GLOBAL_SETTINGS_SECRET_FIELDS: Tuple[str, ...] = (
    "telegram_bot_token",
    "webdav_password",
    "wecom_webhook_url",
    "feishu_webhook_url",
    "dingtalk_webhook_url",
    "discord_webhook_url",
    "server_chan_send_key",
    "bark_url",
    "custom_url",
    "apprise_urls",
    "global_proxy",
)


def decrypt_global_settings_fields(
    raw: Mapping[str, Any],
) -> Tuple[Dict[str, Any], bool, Set[str]]:
    """解密全局设置中的敏感字段，不改动入参。

    Returns:
        (解密后的副本, 是否存在待迁移的旧明文, 解密失败的字段集合)
        - 解密失败字段按未配置（None）返回，避免把密文透传给业务层或误发通知；
          原始密文由调用方在保存时保留。
        - 旧明文不在此处改写，由调用方触发一次原子迁移。
    """
    result: Dict[str, Any] = dict(raw)
    needs_migration = False
    failed_fields: Set[str] = set()
    for field in GLOBAL_SETTINGS_SECRET_FIELDS:
        if field not in result:
            continue
        value = result[field]
        if not isinstance(value, str) or not value:
            continue
        if secret_security.is_encrypted_secret(value):
            try:
                result[field] = secret_security.decrypt_secret(value)
            except Exception as exc:
                _logger.warning(
                    "全局设置字段 %s 解密失败（APP_SECRET_KEY 变更或密文损坏），"
                    "按未配置处理: %s",
                    field,
                    type(exc).__name__,
                )
                result[field] = None
                failed_fields.add(field)
        else:
            needs_migration = True
    return result, needs_migration, failed_fields


def _is_decryptable_ciphertext(value: str) -> bool:
    """值是否为当前 APP_SECRET_KEY 可解开的合法密文。

    仅凭 ``fernet:`` 前缀无法区分「可解密的历史密文」与碰巧以该前缀开头的
    明文（或被其它密钥加密/损坏的密文）；必须尝试解密，避免把真正的明文
    直接落盘或在读取时误判为解密失败而丢失。
    """
    if not secret_security.is_encrypted_secret(value):
        return False
    try:
        secret_security.decrypt_secret(value)
        return True
    except Exception:
        return False


def encrypt_plaintext_global_settings_fields(
    raw: Mapping[str, Any],
) -> Dict[str, Any]:
    """把旧版明文敏感字段加密；已有 ``fernet:`` 前缀的值原样保留。

    迁移阶段只处理明确未加密的字段：无法解密的旧密文（APP_SECRET_KEY
    变更或损坏）必须原样保留，不能把密文当明文再次加密而永久破坏数据。
    """
    result: Dict[str, Any] = dict(raw)
    for field in GLOBAL_SETTINGS_SECRET_FIELDS:
        if field not in result:
            continue
        value = result[field]
        if (
            isinstance(value, str)
            and value
            and not secret_security.is_encrypted_secret(value)
        ):
            result[field] = secret_security.encrypt_secret(value)
    return result


def _encrypt_setting_value(value: Any) -> Any:
    """加密单个敏感值；已可解密的密文原样保留，避免二次加密。"""
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    if not value:
        return value
    if _is_decryptable_ciphertext(value):
        return value
    return secret_security.encrypt_secret(value)


def build_global_settings_disk_payload(
    *,
    merged: Mapping[str, Any],
    incoming: Mapping[str, Any],
    raw_disk: Mapping[str, Any],
) -> Dict[str, Any]:
    """构造写盘载荷：敏感字段统一加密，保留未修改的历史密文。

    - ``incoming`` 显式为 None 表示清除（仅对支持 None 清除的字段生效）
    - 原盘为密文时：
        - 解密成功且明文未变化 → 保留原密文（避免无意义重加密）
        - 解密失败（APP_SECRET_KEY 变更/损坏）且本次未显式替换 → 保留原密文，
          避免误清空或把密文当明文二次加密
    """
    payload: Dict[str, Any] = dict(merged)
    for field in GLOBAL_SETTINGS_SECRET_FIELDS:
        raw_value = raw_disk.get(field)
        value = payload.get(field)
        raw_encrypted = isinstance(
            raw_value, str
        ) and secret_security.is_encrypted_secret(raw_value)

        if value is None or (isinstance(value, str) and not value):
            if raw_encrypted:
                # 未显式清除，或原密文无法用当前密钥解开（整份设置回写会把
                # 解密失败字段带成 None）：保留原密文等待正确密钥恢复，避免误清空
                if field not in incoming or not _is_decryptable_ciphertext(raw_value):
                    payload[field] = raw_value
            continue

        if raw_encrypted:
            try:
                if secret_security.decrypt_secret(raw_value) == value:
                    payload[field] = raw_value
                    continue
            except Exception:
                if field not in incoming or raw_value == value:
                    payload[field] = raw_value
                    continue
        payload[field] = _encrypt_setting_value(value)
    return payload
