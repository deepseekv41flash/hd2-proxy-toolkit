"""DSH-REPLAY-CUSTOMIZE-V1：头指纹不泄值 / 完整请求只在内存 / 重放默认 dry-run。"""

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


def test_replay_without_record_is_error():
    p = _fake_proxy()
    res = srv.Proxy.replay_customize_put(p, dry_run=True)
    assert res["ok"] is False and "error" in res


def test_replay_dry_run_never_opens_socket(monkeypatch):
    import socket

    p = _fake_proxy()
    srv.Proxy._remember_customize_put(p, "PUT", PATH, _head(), b"{}")

    def boom(*a, **k):
        raise AssertionError("dry-run 不该建立任何连接")

    monkeypatch.setattr(socket, "create_connection", boom)
    res = srv.Proxy.replay_customize_put(p, dry_run=True)
    assert res["ok"] is True and res["dry_run"] is True
    assert res["header_count"] >= 1 and res["body_changed"] is False


def test_replay_body_override_marks_changed():
    p = _fake_proxy()
    srv.Proxy._remember_customize_put(p, "PUT", PATH, _head(), b"{}")
    res = srv.Proxy.replay_customize_put(p, body_override=b'{"b":2}', dry_run=True)
    assert res["body_changed"] is True and res["body_bytes"] == 7


def test_cli_default_is_dry_run(monkeypatch):
    from hd2proxy import __main__ as cli

    seen = {}

    def fake_api(path, method="GET", body=None, token=None, url=None, timeout=90):
        seen["path"] = path
        seen["body"] = body
        return {"ok": True, "dry_run": True}

    monkeypatch.setattr(cli, "_api", fake_api)
    monkeypatch.setattr(cli, "_out", lambda obj: None)

    # 默认（不带 --send）：不带 confirm ⇒ 控制面走 dry-run
    rc = cli.cmd_replay_customize(types.SimpleNamespace(send=False, body_file="", url="", token=""))
    assert rc == cli.OK and "confirm" not in (seen["body"] or {})
    # --send 才带 confirm
    cli.cmd_replay_customize(types.SimpleNamespace(send=True, body_file="", url="", token=""))
    assert seen["body"]["confirm"] is True
