"""静默失败的三类原因必须能"说出来"：证书未受信任 / 系统代理绕过 hosts / started_at 漂移。

2026-12-11 事故（用户只看到游戏报 HTTP 422，GUI 一切正常）：
1. 引擎续期换发了新 CA（9532EE79F95A → E22D6C6AC393），信任库里还是旧 CA ⇒ 客户端 TLS 被拒；
   但 `/status` 走的是 `cert_status(check_trust=False)`，这条警告**从来没进过 GUI**。
2. Clash 的系统代理开着（127.0.0.1:7897），客户端把 CONNECT 直接丢给代理、不做 hosts 解析
   ⇒ hosts 重定向被整条绕过，引擎 `req=0`，那 422 是真实服务器给的。
3. `GET /state` 返回的 `started_at` 取的是"现在"，每次调用都变，被误判成 GET 有副作用。
"""

import time

import pytest

from hd2proxy.engine import certs, control, server, sysprobe


# ---------------------------------------------------------------- ProxyOverride 匹配

@pytest.mark.parametrize("host,override,expect", [
    ("localhost", "localhost;127.*;*.local;<local>", True),
    ("api.live.prod.thehelldiversgame.com", "localhost;127.*;*.local;<local>", False),
    ("sub.local", "localhost;*.local", True),
    ("local", "localhost;*.local", True),          # *.local 也覆盖裸名
    ("127.0.0.1", "127.*", True),
    ("100.67.166.116", "127.*;192.168.*", False),
    ("foo.example.com", ".example.com", True),
    ("intranet", "<local>", True),
    ("a.b.c", "<local>", False),
    ("anything", "", False),
    ("api.live.prod.thehelldiversgame.com", "*.thehelldiversgame.com", True),
])
def test_proxy_bypass_matcher(host, override, expect):
    assert sysprobe._proxy_bypasses(host, override) is expect


def test_system_proxy_shape_is_stable():
    """形状固定（值随机器变，不锁具体内容），GUI/CLI 才有得读。"""
    r = sysprobe.system_proxy("api.live.prod.thehelldiversgame.com")
    for key in ("enabled", "server", "override", "would_bypass_hosts", "reason"):
        assert key in r
    assert isinstance(r["enabled"], bool)
    assert isinstance(r["would_bypass_hosts"], bool)


# ---------------------------------------------------------------- 告警汇总

def test_status_warnings_surfaces_untrusted_cert():
    sp = {"enabled": False}
    w = server.status_warnings({"warnings": ["证书未受信任：当前 CA 不在受信任根存储"]}, sp)
    assert w == ["证书未受信任：当前 CA 不在受信任根存储"]


def test_status_warnings_surfaces_system_proxy():
    sp = {"enabled": True, "server": "127.0.0.1:7897", "would_bypass_hosts": True}
    w = server.status_warnings({}, sp, "api.live.prod.thehelldiversgame.com", "100.67.166.116")
    assert len(w) == 1
    assert "系统代理" in w[0] and "127.0.0.1:7897" in w[0]
    assert "100.67.166.116" in w[0], "要告诉用户把域名映射到哪个地址"


def test_status_warnings_quiet_when_proxy_is_bypassed():
    sp = {"enabled": True, "server": "127.0.0.1:7897", "would_bypass_hosts": False}
    assert server.status_warnings({}, sp) == []


def test_status_warnings_silent_when_all_healthy():
    assert server.status_warnings({"warnings": []}, {"enabled": False}) == []


# ---------------------------------------------------------------- 信任检查缓存

def _ctx():
    class C:
        cert_dir = "unused"
        _trust_cache = None
    return C()


def test_cert_trust_is_cached_within_ttl(monkeypatch):
    calls = {"n": 0}

    def fake(cert_dir, **kw):
        calls["n"] += 1
        return {"trusted": kw.get("check_trust"), "warnings": ["w"] if kw.get("check_trust") else []}

    monkeypatch.setattr(certs, "cert_status", fake)
    c = _ctx()
    first = server.EngineContext._cert_with_trust(c)
    second = server.EngineContext._cert_with_trust(c)
    assert calls["n"] == 1, "60s 内只允许查一次信任库（轮询是 0.6s）"
    assert first == second
    assert first["trusted"] is True, "查的时候必须 check_trust=True"


def test_cert_trust_refreshes_after_ttl(monkeypatch):
    calls = {"n": 0}

    def fake(cert_dir, **kw):
        calls["n"] += 1
        return {"trusted": True}

    monkeypatch.setattr(certs, "cert_status", fake)
    c = _ctx()
    server.EngineContext._cert_with_trust(c)
    c._trust_cache = (time.time() - 61, c._trust_cache[1])
    server.EngineContext._cert_with_trust(c)
    assert calls["n"] == 2


# ---------------------------------------------------------------- started_at 不得漂移

def test_state_started_at_is_engine_start_not_now():
    srv = control.ControlServer(None, port=0)
    try:
        srv.started_at = time.time() - 3600          # 假装引擎跑了一小时
        a = srv.state()["started_at"]
        time.sleep(1.1)
        b = srv.state()["started_at"]
        assert a == b, "GET /state 不该让 started_at 变"
        assert a != control._now(), "不能是'现在'"
    finally:
        srv.httpd.server_close()


# ---------------------------------------------------------------- CRL 端口漂移（Error 35）

def _cert_with_cdp(path, url):
    """造一张带 CRL 分发点的自签证书，用于验证端口提取。"""
    from datetime import datetime, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "t")])
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)
            .public_key(key.public_key())
            .serial_number(1)
            .not_valid_before(datetime(2026, 1, 1, tzinfo=timezone.utc))
            .not_valid_after(datetime(2027, 1, 1, tzinfo=timezone.utc))
            .add_extension(x509.CRLDistributionPoints([
                x509.DistributionPoint(
                    full_name=[x509.UniformResourceIdentifier(url)],
                    relative_name=None, reasons=None, crl_issuer=None)]),
                critical=False)
            .sign(key, hashes.SHA256()))
    (path / "server.pem").write_bytes(
        cert.public_bytes(serialization.Encoding.PEM))


def test_crl_port_from_cert_reads_cdp_port(tmp_path):
    """2026-12-12 事故：CDP 写 18080、服务听 8080 ⇒ Schannel 取不到 CRL ⇒ 游戏 Error 35。"""
    _cert_with_cdp(tmp_path, "http://127.0.0.1:18080/ca.crl")
    assert certs.crl_port_from_cert(tmp_path) == 18080


def test_crl_port_from_cert_handles_missing_and_broken(tmp_path):
    assert certs.crl_port_from_cert(tmp_path) is None, "没有证书 → None"
    (tmp_path / "server.pem").write_text("{not a cert", encoding="utf-8")
    assert certs.crl_port_from_cert(tmp_path) is None, "坏证书 → None"


def test_system_proxy_warning_is_not_overclaiming():
    """内核线纠正：不要断言"游戏会直连官方服"——是否绕过取决于客户端 HTTP 栈。"""
    sp = {"enabled": True, "server": "127.0.0.1:7897", "would_bypass_hosts": True}
    w = server.status_warnings({}, sp, "api.live.prod.thehelldiversgame.com", "100.67.166.116")
    text = w[0]
    assert "取决于" in text, "要说清取决于客户端栈"
    assert "游戏会直连官方服" not in text, "不许下武断结论"
    assert "100.67.166.116" in text, "仍要给出可执行的映射目标"
