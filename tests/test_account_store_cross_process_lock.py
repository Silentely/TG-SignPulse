"""PERS-8 回归测试：accounts.json 跨进程文件锁、跨进程缓存可见性、同线程重入与超时。"""

from __future__ import annotations

import json
import logging
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from backend.utils import tg_session
from tg_signer.security import decrypt_secret, is_encrypted_secret

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_worker_script(code: str, data_dir: Path) -> subprocess.Popen:
    env = os.environ.copy()
    env["APP_DATA_DIR"] = str(data_dir)
    env["APP_SECRET_KEY"] = "test-secret-key-0123456789abcdef"
    env["PYTHONPATH"] = str(_REPO_ROOT)
    return subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=str(_REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


class TestCrossProcessAccountStoreLock:
    def test_two_processes_concurrent_updates_preserve_all_fields(self, tmp_path: Path):
        """真双进程并发修改不同账号及同账号不同字段，多轮压测无 Lost Update。"""
        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        rounds = 20

        worker_a = f"""
from backend.utils.tg_session import set_account_profile
for i in range({rounds}):
    set_account_profile("acc_a", remark=f"a-{{i}}")
    set_account_profile("shared", remark=f"shared-remark-{{i}}")
"""
        worker_b = f"""
from backend.utils.tg_session import set_account_profile
for i in range({rounds}):
    set_account_profile("acc_b", proxy=f"socks5://127.0.0.1:{{1080 + i}}")
    set_account_profile("shared", proxy=f"socks5://127.0.0.1:{{2080 + i}}")
"""

        proc_a = _run_worker_script(worker_a, data_dir)
        proc_b = _run_worker_script(worker_b, data_dir)
        out_a, err_a = proc_a.communicate(timeout=30)
        out_b, err_b = proc_b.communicate(timeout=30)

        assert proc_a.returncode == 0, f"worker A failed: {out_a}\n{err_a}"
        assert proc_b.returncode == 0, f"worker B failed: {out_b}\n{err_b}"

        store_path = data_dir / "sessions" / "accounts.json"
        lock_path = data_dir / "sessions" / "accounts.json.lock"
        assert store_path.exists()
        assert lock_path.exists()
        if os.name == "posix":
            assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600

        data = json.loads(store_path.read_text(encoding="utf-8"))
        accounts = data["accounts"]
        assert accounts["acc_a"]["remark"] == f"a-{rounds - 1}"
        acc_b_proxy = accounts["acc_b"]["proxy"]
        shared_proxy = accounts["shared"]["proxy"]
        assert is_encrypted_secret(acc_b_proxy)
        assert is_encrypted_secret(shared_proxy)
        assert decrypt_secret(acc_b_proxy) == f"socks5://127.0.0.1:{1080 + rounds - 1}"
        assert accounts["shared"]["remark"] == f"shared-remark-{rounds - 1}"
        assert decrypt_secret(shared_proxy) == f"socks5://127.0.0.1:{2080 + rounds - 1}"

    def test_external_process_write_visible_immediately_within_ttl(
        self, isolated_env: Path
    ):
        """外部进程写入 accounts.json 后，本进程在 2s TTL 内立即读到新值。"""
        tg_session._account_store_cache.clear()
        # 首次读取建立缓存（文件尚不存在）
        assert tg_session.list_account_names() == []

        # 子进程写入账号
        writer_code = """
from backend.utils.tg_session import set_account_profile
set_account_profile("ext_acc", remark="from-external-proc")
"""
        proc = _run_worker_script(writer_code, isolated_env)
        out, err = proc.communicate(timeout=15)
        assert proc.returncode == 0, f"external writer failed: {out}\n{err}"

        # 仍在 2s TTL 内，不手动清缓存也必须立即看到新值
        assert tg_session.list_account_names() == ["ext_acc"]
        assert tg_session.get_account_profile("ext_acc")["remark"] == (
            "from-external-proc"
        )

        # 外部进程再次原子更新同账号字段
        writer_code_2 = """
from backend.utils.tg_session import set_account_profile
set_account_profile("ext_acc", remark="updated-v2", proxy="socks5://1.2.3.4:1080")
"""
        proc2 = _run_worker_script(writer_code_2, isolated_env)
        out2, err2 = proc2.communicate(timeout=15)
        assert proc2.returncode == 0, f"external writer 2 failed: {out2}\n{err2}"

        profile = tg_session.get_account_profile("ext_acc")
        assert profile["remark"] == "updated-v2"
        assert profile["proxy"] == "socks5://1.2.3.4:1080"

        # 外部删除 accounts.json 也必须立即反映
        store_path = tg_session._account_store_path()
        store_path.unlink()
        assert tg_session.list_account_names() == []

    def test_update_critical_section_forces_fresh_disk_read(self, isolated_env: Path):
        """更新临界区强制从磁盘重读最新内容，即使缓存被预先塞入旧值也不丢字段。"""
        tg_session.set_account_profile("acc1", remark="initial")
        # 外部写一个新字段
        store_path = tg_session._account_store_path()
        raw = json.loads(store_path.read_text(encoding="utf-8"))
        raw["accounts"]["acc1"]["proxy"] = "socks5://9.9.9.9:1080"
        store_path.write_text(json.dumps(raw), encoding="utf-8")

        # 即使缓存中手工注入同一签名的陈旧 dict，更新路径仍应失效缓存并重读磁盘
        sig = tg_session._account_store_file_signature(store_path)
        tg_session._account_store_cache[str(store_path)] = (
            1e18,
            sig,
            {"accounts": {"acc1": {"remark": "stale"}}},
        )

        tg_session.set_account_status("acc1", status="connected")
        profile = tg_session.get_account_profile("acc1")
        assert profile["proxy"] == "socks5://9.9.9.9:1080"
        assert profile["remark"] == "initial"
        assert profile["status"] == "connected"

    def test_same_thread_nested_lock_does_not_deadlock(self, isolated_env: Path):
        """同线程嵌套进入 @_serialize_account_store_update 不死锁，退出后正确释放文件锁。"""
        from filelock import FileLock

        @tg_session._serialize_account_store_update
        def outer_update() -> None:
            tg_session.set_account_profile("nested_acc", remark="outer")
            tg_session.set_account_status("nested_acc", status="connected")

        outer_update()
        profile = tg_session.get_account_profile("nested_acc")
        assert profile["remark"] == "outer"
        assert profile["status"] == "connected"

        # 确认文件锁已被完全释放：独立 FileLock 可立即以 timeout=0 获取
        lock_path = tg_session._account_store_lock_path(
            tg_session._account_store_path()
        )
        probe_lock = FileLock(str(lock_path), timeout=0)
        probe_lock.acquire(timeout=0)
        probe_lock.release()

    def test_lock_timeout_raises_clear_error_and_logs_warning(
        self,
        isolated_env: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        """跨进程锁被其它进程长期占用时，超时抛出 AccountStoreLockTimeoutError 并记 warning。"""
        store_path = tg_session._account_store_path()
        lock_path = tg_session._account_store_lock_path(store_path)

        holder_code = f"""
import sys, time
from filelock import FileLock
lk = FileLock({str(lock_path)!r}, timeout=5)
lk.acquire()
print("LOCKED", flush=True)
time.sleep(5)
lk.release()
"""
        holder = _run_worker_script(holder_code, isolated_env)
        try:
            ready_line = holder.stdout.readline().strip()
            assert ready_line == "LOCKED"

            monkeypatch.setattr(tg_session, "_ACCOUNT_STORE_LOCK_TIMEOUT", 0.15)
            with caplog.at_level(logging.WARNING, logger="backend.tg_session"):
                with pytest.raises(
                    tg_session.AccountStoreLockTimeoutError,
                    match="Timed out.*account store lock",
                ):
                    tg_session.set_account_profile("blocked_acc", remark="x")

            assert any("跨进程文件锁超时" in rec.getMessage() for rec in caplog.records)
        finally:
            holder.terminate()
            try:
                holder.wait(timeout=5)
            except subprocess.TimeoutExpired:
                holder.kill()
                holder.wait(timeout=5)
