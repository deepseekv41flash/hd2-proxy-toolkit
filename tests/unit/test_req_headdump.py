"""签名研究用「请求头 + body」落盘通道（默认关闭）。

内核线验收离线签名器需要 `ct` / `Key_ID` / `X-Signature` / `User-Agent` 原样值，
而既有 `capture_request()` 明确**不写 header**（防 token 落盘）。所以这里锁三件事：
1. **不设环境变量就完全不生效**（不能让正常用户无意中把签名头写进磁盘）；
2. 路径按白名单过滤；
3. 写盘前 `Authorization` / `Cookie` 必须被脱敏，而签名头与 UA 原样保留。
"""

import json

import pytest

from hd2proxy.engine.hooks import capture as cap

HEAD = (
    "PUT /api/Progression/Items/Customize/v2?x=1 HTTP/1.1\r\n"
    "Host: api.live.prod.thehelldiversgame.com\r\n"
    "Authorization: Bearer SUPERSECRET\r\n"
    "User-Agent: HD2/1.0 (build 47662; 72-char-agent-string-here)\r\n"
    "ct: 0123456789abcdef0123456789abcdef\r\n"
    "Key_ID: 0123abcd\r\n"
    "X-Signature: FEDCBA9876543210FEDCBA9876543210\r\n"
    "Content-Length: 187\r\n"
    "\r\n"
).encode("iso-8859-1")
BODY = b'{"customizations":[]}' + b"\x00" * 168


@pytest.fixture
def dumpdir(tmp_path, monkeypatch):
    monkeypatch.setenv("HD2PROXY_REQ_HEADDUMP", str(tmp_path))
    monkeypatch.setenv("HD2PROXY_REQ_HEADDUMP_PATHS", "Progression/Items/Customize")
    return tmp_path


def test_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("HD2PROXY_REQ_HEADDUMP", raising=False)
    cap.capture_request_head("/api/Progression/Items/Customize/v2", HEAD, BODY, "PUT")
    assert list(tmp_path.iterdir()) == [], "没开开关就一个文件都不能写"


def test_captures_head_and_body_and_redacts_secrets(dumpdir):
    cap.capture_request_head("/api/Progression/Items/Customize/v2", HEAD, BODY, "PUT")
    files = sorted(p.name for p in dumpdir.iterdir())
    assert "index.json" in files
    head_file = [f for f in files if f.endswith(".txt")][0]
    body_file = [f for f in files if f.endswith(".bin")][0]

    text = (dumpdir / head_file).read_text(encoding="utf-8")
    assert "SUPERSECRET" not in text, "Authorization 必须脱敏"
    assert "Key_ID: 0123abcd" in text, "Key_ID 要原样留下（不是凭据）"
    assert "X-Signature: FEDCBA9876543210FEDCBA9876543210" in text
    assert "72-char-agent-string-here" in text, "User-Agent 原样"
    assert (dumpdir / body_file).read_bytes() == BODY, "body 必须逐字节一致"

    idx = json.loads((dumpdir / "index.json").read_text(encoding="utf-8"))
    assert len(idx) == 1
    e = idx[0]
    assert e["method"] == "PUT" and e["path"].startswith("/api/Progression/Items/Customize")
    assert e["body_bytes"] == len(BODY) and e["body_complete"] is True
    assert e["body_gzip"] is False


def test_path_allowlist(dumpdir):
    cap.capture_request_head("/api/Progression/inventory", HEAD, BODY, "POST")
    assert not (dumpdir / "index.json").exists(), "白名单外的路径不落盘"


def test_gzip_body_is_stored_raw_plus_decoded(dumpdir):
    import gzip
    plain = b'{"a":1}'
    packed = gzip.compress(plain)
    cap.capture_request_head("/api/Progression/Items/Customize/v2", HEAD, packed, "PUT")
    e = json.loads((dumpdir / "index.json").read_text(encoding="utf-8"))[0]
    assert e["body_gzip"] is True
    assert (dumpdir / e["body_file"]).read_bytes() == packed, "原始字节要留（签名算的是它）"
    assert [f for f in dumpdir.iterdir() if f.name.endswith(".gunzip.bin")]


def test_multiple_requests_do_not_overwrite(dumpdir):
    cap.capture_request_head("/api/Progression/Items/Customize/v2", HEAD, BODY, "PUT")
    cap.capture_request_head("/api/Progression/Items/Customize/v2", HEAD, BODY + b"x", "PUT")
    idx = json.loads((dumpdir / "index.json").read_text(encoding="utf-8"))
    assert [e["n"] for e in idx] == [1, 2]
    assert len([f for f in dumpdir.iterdir() if f.name.endswith(".bin")]) == 2
