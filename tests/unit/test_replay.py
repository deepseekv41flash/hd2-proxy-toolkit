"""头指纹 / 内存摘要：只做取证，**不含发送能力**。

本仓的产品边界：抓得到、看得清、不改坏。重放/构造请求不属于本仓能力。
"""

import json
import types

from hd2proxy.engine import server as srv

CRLF = bytes((13, 10))
PATH = "/api/Progression/Items/Customize/v2"


def test_header_fingerprint_never_leaks_value():
    hdrs = {"Content-Type": "application/json", "X-Hd2-Signature": "SUPERSECRET-abc123"}
    out = srv._header_fingerprint(hdrs)
    assert "Content-Type:" in out and "X-Hd2-Signature:" in out
    assert "SUPERSECRET" not in out            # 值绝不进日志
    for part in out.split(", "):
        name, length, digest = part.rsplit(":", 2)
        assert length.isdigit() and len(digest) == 8


def _fake_proxy():
    p = types.SimpleNamespace()
    p.last_customize_put = None
    p.REPLAY_MAX_BODY = 256 * 1024
    return p


def _head(path=PATH, secret=b"abcdef"):
    return (b"PUT " + path.encode() + b" HTTP/1.1" + CRLF
            + b"Host: api.live.prod.thehelldiversgame.com" + CRLF
            + b"X-Secret-Token: " + secret + CRLF
            + b"Content-Length: 5" + CRLF)


def test_remember_and_summary_hide_header_values():
    p = _fake_proxy()
    srv.Proxy._remember_customize_put(p, "PUT", PATH, _head(), b'{"a":1}')
    s = srv.Proxy._replay_summary(p)
    assert s["available"] is True
    assert s["body_bytes"] == 7 and s["method"] == "PUT"
    assert "X-Secret-Token" in s["header_names"]
    assert "abcdef" not in json.dumps(s)       # 摘要里绝不出现头的值


def test_no_send_capability_in_engine():
    """产品边界：本仓**不提供**重放/发送能力（该能力已移除）。"""
    assert not hasattr(srv.Proxy, "replay_customize_put")
