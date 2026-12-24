"""数字按钮引号归一化（保留负号/小数点）与 SOCKS 省略端口默认 1080 回归测试。"""

from __future__ import annotations

import pytest

from backend.utils.proxy import build_proxy_dict, validate_proxy_url
from tg_signer.compat import clean_text_for_match
from tg_signer.core.client import get_proxy


def test_clean_text_for_match_strips_quotes_and_preserves_negative_and_decimal():
    assert clean_text_for_match('"-3.5"') == "-3.5"
    assert clean_text_for_match("'3.5'") == "3.5"
    assert clean_text_for_match("「42」") == "42"
    assert clean_text_for_match("`-12`") == "-12"
    assert clean_text_for_match("《-0.75》") == "-0.75"
    assert clean_text_for_match("“-3.5”") == "-3.5"

    # 关键安全断言：负数与正数绝不误匹配（含中文/字母前文上下文）
    assert clean_text_for_match('"-3.5"') != clean_text_for_match('"3.5"')
    assert clean_text_for_match("-42") != clean_text_for_match("42")
    assert clean_text_for_match("温度为-3.5度") == "温度为-3.5度"
    assert clean_text_for_match("温度为-3.5度") != clean_text_for_match("温度为3.5度")
    assert clean_text_for_match("选项-3.5") == "选项-3.5"
    assert clean_text_for_match("答案为-3.5") == "答案为-3.5"
    assert clean_text_for_match("ans:-3.5") == "ans-3.5"

    # 非数字上下文的连字符与句点仍正常剥离，不影响既有文本/Emoji 按钮匹配
    assert clean_text_for_match("签到 - 每日") == "签到每日"
    assert clean_text_for_match("🐸 青蛙") == "🐸青蛙"
    assert clean_text_for_match("...") == "..."


def test_proxy_parsers_default_socks_port_1080_and_require_explicit_http_port():
    # 1. socks4 / socks5 省略端口默认补 1080（tg_signer.core.client.get_proxy）
    p_s5 = get_proxy("socks5://127.0.0.1")
    assert p_s5 is not None
    assert p_s5["scheme"] == "socks5"
    assert p_s5["hostname"] == "127.0.0.1"
    assert p_s5["port"] == 1080

    p_s4 = get_proxy("socks4://proxy.local")
    assert p_s4 is not None
    assert p_s4["scheme"] == "socks4"
    assert p_s4["hostname"] == "proxy.local"
    assert p_s4["port"] == 1080

    p_s5_auth = get_proxy("socks5://alice:secret@proxy.local")
    assert p_s5_auth is not None
    assert p_s5_auth["port"] == 1080
    assert p_s5_auth["username"] == "alice"
    assert p_s5_auth["password"] == "secret"

    # 2. socks4 / socks5 省略端口默认补 1080（backend.utils.proxy.build_proxy_dict）
    b_s5 = build_proxy_dict("socks5://127.0.0.1")
    assert b_s5 == {"scheme": "socks5", "hostname": "127.0.0.1", "port": 1080}

    b_s4 = build_proxy_dict("socks4://proxy.local")
    assert b_s4 == {"scheme": "socks4", "hostname": "proxy.local", "port": 1080}

    # 3. http / https 省略端口拒绝，不静默猜 8080
    assert get_proxy("http://proxy.local") is None
    assert get_proxy("https://proxy.local") is None
    assert build_proxy_dict("http://proxy.local") is None
    assert build_proxy_dict("https://proxy.local") is None

    with pytest.raises(ValueError, match="端口"):
        validate_proxy_url("http://proxy.local")
    with pytest.raises(ValueError, match="端口"):
        validate_proxy_url("https://proxy.local")

    # 4. http / https 显式指定端口正常工作，非法裸串仍返回 None
    assert get_proxy("http://proxy.local:8080")["port"] == 8080
    assert build_proxy_dict("https://proxy.local:8443")["port"] == 8443
    assert get_proxy("not_valid_proxy") is None
    assert build_proxy_dict("not_valid_proxy") is None
