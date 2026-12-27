"""Telegram 面板凭据与账号代理的落盘边界。"""

import json

import pytest

from backend.services.config import ConfigService
from backend.services.config_workflows import read_redacted_telegram_config
from backend.services.telegram.accounts import _resolve_proxy_and_device_kwargs
from backend.services.telegram.credentials import resolve_account_credentials
from backend.utils import tg_session
from tg_signer import security

API_HASH = "fixture-panel-hash-for-disk-tests"
PROXY = "socks5://test-user:test-password@proxy.example:1080"


def test_startup_audits_remaining_plaintext_without_logging_credentials(
    isolated_env, monkeypatch, caplog
):
    from backend.main import _migrate_telegram_secrets
    from backend.services.config import get_config_service
    from backend.utils import atomic_io

    panel = get_config_service()._get_telegram_config_file()
    panel.parent.mkdir(parents=True, exist_ok=True)
    panel.write_text(json.dumps({"api_hash": API_HASH}))
    accounts = tg_session._account_store_path()
    accounts.write_text(
        json.dumps(
            {
                "accounts": {
                    "private-account": {"api_hash": "fernet:bad", "proxy": PROXY}
                }
            }
        )
    )

    def fail_account_write(*args):
        raise OSError(PROXY)

    monkeypatch.setattr(atomic_io, "write_json_atomic", fail_account_write)
    with caplog.at_level("INFO", logger="backend.startup"):
        _migrate_telegram_secrets()

    assert "Telegram api_hash 迁移后剩余明文凭据数=0" in caplog.text
    assert "账号 api_hash / proxy 迁移后剩余明文凭据数=1" in caplog.text
    assert "加密迁移失败，下次启动将重试: OSError" in caplog.text
    assert PROXY not in caplog.text
    assert API_HASH not in caplog.text
    assert "private-account" not in caplog.text


def test_config_save_reads_and_exports_with_existing_redaction(isolated_env):
    service = ConfigService()
    assert service.save_telegram_config("12345", API_HASH)
    path = service._get_telegram_config_file()
    raw = json.loads(path.read_text())

    assert raw["api_id"] == "12345"
    assert security.is_encrypted_secret(raw["api_hash"])
    assert service.get_telegram_config()["configured_api_hash"] == API_HASH
    assert read_redacted_telegram_config()["api_hash"] == "fixt****ests"
    exported = service.export_all_configs()
    assert API_HASH not in exported
    assert raw["api_hash"] not in exported
    assert json.loads(exported)["settings"]["telegram"]["api_hash"] == "***MASKED***"


def test_proxy_round_trip_keep_and_clear(isolated_env):
    tg_session.set_account_profile("alice", proxy=f" {PROXY} ")
    path = tg_session._account_store_path()
    encrypted = json.loads(path.read_text())["accounts"]["alice"]["proxy"]
    assert security.is_encrypted_secret(encrypted)
    assert security.decrypt_secret(encrypted) == PROXY
    assert tg_session.get_account_profile("alice")["proxy"] == PROXY
    assert tg_session.get_account_proxy("alice") == PROXY

    tg_session.set_account_profile("alice", remark="keep proxy")
    assert json.loads(path.read_text())["accounts"]["alice"]["proxy"] == encrypted
    tg_session.set_account_profile("alice", proxy="")
    assert tg_session.get_account_proxy("alice") is None
    assert json.loads(path.read_text())["accounts"]["alice"]["proxy"] == ""


def test_account_profile_write_encrypts_legacy_hash_without_proxy(isolated_env):
    path = tg_session._account_store_path()
    path.write_text(
        json.dumps({"accounts": {"alice": {"api_id": 123, "api_hash": "legacy-hash"}}})
    )

    tg_session.set_account_profile("alice", remark="updated")

    entry = json.loads(path.read_text())["accounts"]["alice"]
    assert security.is_encrypted_secret(entry["api_hash"])
    assert security.decrypt_secret(entry["api_hash"]) == "legacy-hash"
    assert entry["api_id"] == 123
    assert entry["remark"] == "updated"


@pytest.mark.parametrize("failure", ["wrong-key", "malformed", "missing-key"])
def test_secret_errors_block_usage_without_fallback(isolated_env, monkeypatch, failure):
    service = ConfigService()
    assert service.save_telegram_config("12345", API_HASH)
    tg_session.set_account_profile("alice", proxy=PROXY)
    panel_path = service._get_telegram_config_file()
    accounts_path = tg_session._account_store_path()
    if failure == "wrong-key":
        monkeypatch.setenv("APP_SECRET_KEY", "different-test-key")
    elif failure == "malformed":
        panel_path.write_text(json.dumps({"api_id": "12345", "api_hash": "fernet:bad"}))
        accounts_path.write_text(
            json.dumps({"accounts": {"alice": {"proxy": "fernet:bad"}}})
        )
    else:
        monkeypatch.delenv("APP_SECRET_KEY")
        monkeypatch.setattr(security, "_secret_key_provider", None)

    panel_before = panel_path.read_bytes()
    accounts_before = accounts_path.read_bytes()
    if failure == "missing-key":
        with pytest.raises(security.SecretKeyError):
            service.get_telegram_config()
        with pytest.raises(security.SecretKeyError):
            service.save_telegram_config("54321", "replacement")
        with pytest.raises(security.SecretKeyError):
            tg_session.set_account_profile(
                "alice", proxy="socks5://replacement.example:1080"
            )
    else:
        with pytest.raises(ValueError, match="Failed to decrypt Telegram api_hash"):
            service.get_telegram_config()
    with pytest.raises(
        tg_session.AccountProxyDecryptionError, match="PROXY_INVALID_BLOCKED"
    ):
        tg_session.resolve_effective_proxy(
            "alice", global_proxy="socks5://global.example:1080"
        )
    with pytest.raises(
        tg_session.AccountProxyDecryptionError, match="PROXY_INVALID_BLOCKED"
    ):
        _resolve_proxy_and_device_kwargs("alice")
    assert tg_session.get_account_profile("alice", for_display=True)["proxy"] is None
    assert panel_path.read_bytes() == panel_before
    assert accounts_path.read_bytes() == accounts_before


def test_migrate_numeric_account_api_hash_as_text(isolated_env):
    path = tg_session._account_store_path()
    path.write_text(json.dumps({"accounts": {"legacy": {"api_hash": 123456}}}))

    tg_session.migrate_account_secret_fields()

    stored = json.loads(path.read_text())["accounts"]["legacy"]["api_hash"]
    assert security.is_encrypted_secret(stored)
    assert security.decrypt_secret(stored) == "123456"
    assert tg_session.get_account_credentials("legacy")["api_hash"] == "123456"


def test_startup_migrates_both_files_once(isolated_env, request):
    service = ConfigService()
    panel_path = service._get_telegram_config_file()
    panel_path.write_text(json.dumps({"api_hash": API_HASH, "other": 7}))
    accounts_path = tg_session._account_store_path()
    existing = security.encrypt_secret(PROXY)
    account_hash = "legacy-account-hash"
    existing_hash = security.encrypt_secret("already-encrypted-account-hash")
    accounts_path.write_text(
        json.dumps(
            {
                "other": 8,
                "accounts": {
                    "legacy": {
                        "api_id": 123,
                        "api_hash": f" {account_hash} ",
                        "proxy": PROXY,
                        "remark": "preserve",
                    },
                    "hash_only": {"api_id": 456, "api_hash": "legacy-hash-only"},
                    "encrypted": {"proxy": existing, "api_hash": existing_hash},
                    "damaged": {"proxy": "fernet:bad", "api_hash": "fernet:bad"},
                    "empty": {"proxy": "", "api_hash": ""},
                    "missing": {"remark": "preserve"},
                },
            }
        )
    )
    before_panel = panel_path.read_bytes()
    before_accounts = accounts_path.read_bytes()
    assert service.get_telegram_config()["configured_api_hash"] == API_HASH
    assert tg_session.get_account_proxy("legacy") == PROXY
    assert resolve_account_credentials("legacy").as_tuple() == (123, account_hash)
    assert panel_path.read_bytes() == before_panel
    assert accounts_path.read_bytes() == before_accounts

    request.getfixturevalue("client")

    panel = json.loads(panel_path.read_text())
    store = json.loads(accounts_path.read_text())
    entries = store["accounts"]
    assert security.is_encrypted_secret(panel["api_hash"])
    assert panel["other"] == 7
    config = service.get_telegram_config()
    assert config["configured"] and not config["is_custom"]
    assert config["configured_api_id"] is None
    assert config["configured_api_hash"] == API_HASH
    assert security.is_encrypted_secret(entries["legacy"]["proxy"])
    assert security.decrypt_secret(entries["legacy"]["proxy"]) == PROXY
    assert security.is_encrypted_secret(entries["legacy"]["api_hash"])
    assert security.decrypt_secret(entries["legacy"]["api_hash"]) == account_hash
    assert resolve_account_credentials("legacy").as_tuple() == (123, account_hash)
    assert tg_session.get_account_proxy("legacy") == PROXY
    assert entries["legacy"]["api_id"] == 123
    assert entries["legacy"]["remark"] == "preserve"
    assert security.is_encrypted_secret(entries["hash_only"]["api_hash"])
    assert resolve_account_credentials("hash_only").as_tuple() == (
        456,
        "legacy-hash-only",
    )
    assert entries["encrypted"] == {"proxy": existing, "api_hash": existing_hash}
    assert entries["damaged"] == {"proxy": "fernet:bad", "api_hash": "fernet:bad"}
    assert entries["empty"] == {"proxy": "", "api_hash": ""}
    assert entries["missing"] == {"remark": "preserve"}
    assert store["other"] == 8

    paths = (panel_path, accounts_path)
    fingerprints = [
        (path.read_bytes(), tg_session._account_store_file_signature(path))
        for path in paths
    ]
    service.migrate_telegram_config_secret()
    tg_session.migrate_account_secret_fields()
    assert [
        (path.read_bytes(), tg_session._account_store_file_signature(path))
        for path in paths
    ] == fingerprints
