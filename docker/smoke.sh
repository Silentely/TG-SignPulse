#!/usr/bin/env bash
set -euo pipefail

image="${1:?用法：bash docker/smoke.sh <本地镜像>}"
cd "$(dirname "${BASH_SOURCE[0]}")/.."
docker image inspect "$image" >/dev/null

smoke_dir="$(mktemp -d)"
project="tg-signpulse-smoke-$$"
export SIGNPULSE_SMOKE_IMAGE="$image"
export SIGNPULSE_SMOKE_USER="0:0"
compose=(docker compose -p "$project" -f docker-compose.yml -f "$smoke_dir/compose.yml")

cleanup() {
  local result="$?"
  if (( result != 0 )); then
    "${compose[@]}" logs --no-color app || true
  fi
  "${compose[@]}" down --volumes || true
  rm -- "$smoke_dir/compose.yml"
  rmdir -- "$smoke_dir"
}
trap cleanup EXIT

# 沿用生产 Compose 的资源和权限设置，隔离测试数据，并禁止外部网络连接。
cat > "$smoke_dir/compose.yml" <<'YAML'
services:
  app:
    image: "${SIGNPULSE_SMOKE_IMAGE}"
    pull_policy: never
    user: "${SIGNPULSE_SMOKE_USER}"
    container_name: !reset null
    ports: !reset []
    network_mode: none
    volumes:
      - smoke-data:/data
    healthcheck:
      interval: 1s
      start_period: 0s
      retries: 30
volumes:
  smoke-data:
YAML

# 模拟由旧版 root 容器创建、未曾记录 schema 版本的持久卷。
"${compose[@]}" run --rm --no-deps -T --entrypoint python app - <<'PY'
import os
import sqlite3
from pathlib import Path

root = Path("/data")
os.chown(root, 0, 0)
root.chmod(0o700)
database = root / "db.sqlite"
with sqlite3.connect(database) as conn:
    conn.execute("""
        CREATE TABLE users (
            id INTEGER PRIMARY KEY,
            username VARCHAR(50) NOT NULL UNIQUE,
            password_hash VARCHAR(255) NOT NULL,
            created_at DATETIME NOT NULL
        )
    """)
    conn.execute("INSERT INTO users VALUES (7, 'admin', 'legacy-hash', '2025-01-01')")
database.chmod(0o400)
settings = root / ".global_settings.json"
settings.write_text("{}\n", encoding="utf-8")
settings.chmod(0o400)
PY

check_running() {
  "${compose[@]}" up -d --wait --wait-timeout 60 app
  "${compose[@]}" exec -T --user 10001:10001 app python - <<'PY'
import json
import os
import sqlite3
import urllib.request
from pathlib import Path

from backend.core.database import SCHEMA_VERSION

base = "http://127.0.0.1:8080"

def read_json(path):
    with urllib.request.urlopen(base + path, timeout=3) as resp:
        return json.load(resp)

assert read_json("/healthz") == {"status": "ok"}
ready = read_json("/readyz")
assert ready["status"] == "ready", ready
assert ready["scheduler_role"] == "primary", ready
with urllib.request.urlopen(base + "/", timeout=3) as resp:
    assert resp.headers.get_content_type() == "text/html"
    assert b'id="app"' in resp.read()

# PID 1 与它启动的实际业务进程都必须以应用身份运行。
children = Path("/proc/1/task/1/children").read_text().split()
assert len(children) == 1, children
for pid in ("1", children[0]):
    status = Path(f"/proc/{pid}/status").read_text().splitlines()
    for field in ("Uid", "Gid"):
        ids = next(row.split()[1:] for row in status if row.startswith(field + ":"))
        assert ids == ["10001"] * 4, (pid, field, ids)

with sqlite3.connect("file:/data/db.sqlite?mode=ro", uri=True) as conn:
    assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    applied = conn.execute("SELECT version FROM schema_version ORDER BY version").fetchall()
    assert applied == [(version,) for version in range(1, SCHEMA_VERSION + 1)], applied
    assert conn.execute(
        "SELECT id, username, password_hash, totp_secret, token_epoch FROM users"
    ).fetchall() == [(7, "admin", "legacy-hash", None, 1)]
settings = Path("/data/.global_settings.json")
assert settings.read_text(encoding="utf-8") == "{}\n"
assert os.access(settings, os.W_OK)
temp_dir = Path("/data/.tg-signpulse-temp").stat()
assert (temp_dir.st_uid, temp_dir.st_gid, temp_dir.st_mode & 0o777) == (10001, 10001, 0o700)
print("健康、就绪、前端静态文件、非 root、持久数据和临时目录校验通过")
PY
}

check_shutdown() {
  local container code
  container="$("${compose[@]}" ps -q app)"
  "${compose[@]}" stop app
  code="$(docker inspect --format '{{.State.ExitCode}}' "$container")"
  case "$code" in
    0|143) ;;
    *) echo "SIGTERM 后异常退出：$code" >&2; return 1 ;;
  esac
  # Uvicorn 可能在完成 lifespan 清理后重新引发 SIGTERM（退出码 143）。
  "${compose[@]}" logs --no-color app | grep -F 'Application shutdown complete.'
}

check_running
check_shutdown

# 同一旧卷重启，验证迁移可重复执行，并覆盖显式指定非 root 用户的路径。
export SIGNPULSE_SMOKE_USER="10001:10001"
check_running
check_shutdown
