"""
账号路由纯函数：状态检测名单规范化、超时钳制、改名目标解析。
"""

from __future__ import annotations

import logging
from typing import Optional

from backend.services.account_profile import (
    find_account_by_name as find_account_by_name,
)
from backend.services.account_profile import (
    resolve_account_rename_target as resolve_account_rename_target,
)
from backend.services.account_status import (
    build_status_check_error_item as build_status_check_error_item,
)
from backend.services.account_status import (
    clamp_status_check_timeout as clamp_status_check_timeout,
)
from backend.services.account_status import (
    normalize_unique_account_names as normalize_unique_account_names,
)

logger = logging.getLogger("backend.accounts_helpers")


def qr_uri_to_data_url(qr_uri: str) -> Optional[str]:
    """将扫码登录 URI 渲染为 PNG data URL；依赖缺失或失败返回 None。"""
    text = str(qr_uri or "").strip()
    if not text:
        return None
    try:
        import base64
        from io import BytesIO

        import qrcode

        qr = qrcode.QRCode(version=1, box_size=8, border=2)
        qr.add_data(text)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = BytesIO()
        img.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode(
            "utf-8"
        )
    except Exception as exc:
        # 渲染失败前端只得 qr_image=null 且无服务端线索；留 debug 便于排查
        logger.debug("扫码登录二维码渲染失败: %s", exc, exc_info=True)
        return None
