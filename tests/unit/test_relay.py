"""relay 模块离线测试：SOCKS5 上游运输。

全部走本机回环：测试里自带一个最小 SOCKS5 服务端夹具（没有就自己写一个，比依赖外部
代理更可靠，也才能验证「我们发出去的字节到底长什么样」）。

覆盖：
  * `parse_spec` 的写法与拒绝路径；
  * `route_label` 不抛异常（`/status` 不能因配置写错整个挂掉）；
  * 无认证 / RFC 1929 认证两条握手分支；
  * 目标地址编码（IPv4 字面量 vs 域名）；
  * `rep != 0` 的拒绝、连不上中转、认证被拒；
  * 不配中转时确实直连（而不是悄悄走回环）。
"""

import socket
import threading

import pytest

from hd2proxy.engine import relay


def _read(conn, n):
    """按字节读满 `n` 个 —— TCP 分段不保证「一次 recv 拿到一整个字段」。"""
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("夹具对端提前断开")
        buf += chunk
    return buf


# --------------------------------------------------------------------------- #
# 夹具：最小 SOCKS5 服务端（一次会话）
# --------------------------------------------------------------------------- #
class FakeSocks:
    """够用的 SOCKS5 服务端：握手 → 记录目标 → 回声。

    `method=0x02` 时走 RFC 1929；`rep` 非 0 直接拒绝；`echo=False` 时握手完就关。
    """

    def __init__(self, *, method=0x00, expect_user=None, expect_pass=None,
                 rep=0x00, echo=True):
        self.method = method
        self.expect_user = expect_user
        self.expect_pass = expect_pass
        self.rep = rep
        self.echo = echo
        self.port = None
        self.seen_methods = None
        self.seen_auth = None
        self.seen_target = None
        self.error = None
        self._thread = None
        self._srv = None
        self._ready = threading.Event()

    # -- 生命周期 ---------------------------------------------------------- #
    def __enter__(self):
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(1)
        self._srv.settimeout(10)
        self.port = self._srv.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        self._ready.wait(5)
        return self

    def __exit__(self, *exc):
        for s in (self._srv,):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        if self._thread is not None:
            self._thread.join(5)
        return False

    @property
    def spec(self):
        return "127.0.0.1:%d" % self.port

    # -- 服务端逻辑 -------------------------------------------------------- #
    def _serve(self):
        self._ready.set()
        try:
            conn, _ = self._srv.accept()
        except (OSError, socket.timeout):
            return
        with conn:
            conn.settimeout(10)
            try:
                self._handshake(conn)
            except Exception as e:      # noqa: BLE001 —— 夹具里记下任何异常，供用例断言
                self.error = e

    def _handshake(self, conn):
        ver, n = _read(conn, 2)
        assert ver == 5
        self.seen_methods = list(_read(conn, n))
        chosen = self.method if self.method in self.seen_methods else 0xFF
        conn.sendall(bytes([5, chosen]))
        if chosen == 0xFF:
            return
        if chosen == 0x02:
            _, ulen = _read(conn, 2)
            user = _read(conn, ulen)
            plen = _read(conn, 1)[0]
            password = _read(conn, plen)
            ok = user.decode() == self.expect_user and password.decode() == self.expect_pass
            self.seen_auth = (user.decode(), password.decode())
            conn.sendall(bytes([1, 0 if ok else 1]))
            if not ok:
                return

        _, cmd, _, atyp = _read(conn, 4)
        assert cmd == 1
        if atyp == 1:
            addr = socket.inet_ntoa(_read(conn, 4))
        elif atyp == 4:
            addr = socket.inet_ntop(socket.AF_INET6, _read(conn, 16))
        else:
            alen = _read(conn, 1)[0]
            addr = _read(conn, alen).decode()
        port = int.from_bytes(_read(conn, 2), "big")
        self.seen_target = (atyp, addr, port)

        conn.sendall(bytes([5, self.rep, 0, 1, 127, 0, 0, 1, 0, 0]))
        if self.rep != 0 or not self.echo:
            return
        while True:
            data = conn.recv(4096)
            if not data:
                return
            conn.sendall(data)


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    """默认环境里没有 HD2PROXY_SOCKS，避免宿主机变量串味。"""
    monkeypatch.delenv(relay.SOCKS_ENV, raising=False)


# --------------------------------------------------------------------------- #
# parse_spec
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("text,host,port,user,password", [
    ("127.0.0.1:1080", "127.0.0.1", 1080, None, None),
    ("  proxy.local:7891  ", "proxy.local", 7891, None, None),
    ("socks5://10.0.0.2:9050", "10.0.0.2", 9050, None, None),
    ("socks5h://10.0.0.2:9050", "10.0.0.2", 9050, None, None),
    ("alice:s3cr3t@gate:1080", "gate", 1080, "alice", "s3cr3t"),
    ("socks5://alice:pw@gate:1080", "gate", 1080, "alice", "pw"),
    ("alice@gate:1080", "gate", 1080, "alice", ""),
    ("[::1]:1080", "::1", 1080, None, None),
])
def test_parse_spec_accepts(text, host, port, user, password):
    spec = relay.parse_spec(text)
    assert (spec.host, spec.port, spec.username, spec.password) == (
        host, port, user, password)


def test_parse_spec_passes_spec_through():
    spec = relay.SocksSpec("h", 1)
    assert relay.parse_spec(spec) is spec


@pytest.mark.parametrize("text", [
    "", "   ", "gate", "gate:", "gate:abc", "gate:0", "gate:70000",
    ":1080", "@gate:1080", "socks5://",
])
def test_parse_spec_rejects(text):
    with pytest.raises(relay.RelayError):
        relay.parse_spec(text)


def test_parse_spec_rejects_overlong_credentials():
    with pytest.raises(relay.RelayError, match="255"):
        relay.parse_spec("%s:pw@gate:1080" % ("u" * 256))


def test_needs_auth_follows_username():
    assert relay.SocksSpec("h", 1).needs_auth is False
    assert relay.SocksSpec("h", 1, "u", "").needs_auth is True


# --------------------------------------------------------------------------- #
# route_label
# --------------------------------------------------------------------------- #
def test_route_label_direct(monkeypatch):
    monkeypatch.setenv(relay.SOCKS_ENV, "")
    assert relay.route_label() == "direct"
    assert relay.route_label(None) == "direct"


def test_route_label_socks():
    assert relay.route_label("127.0.0.1:1080") == "socks5://127.0.0.1:1080"


def test_route_label_never_raises():
    """配置写错时给出一段可读文本，而不是让 /status 抛异常。"""
    label = relay.route_label("not-a-valid-spec")
    assert label.startswith("invalid(")
    assert "host:port" in label


def test_route_label_from_env(monkeypatch):
    monkeypatch.setenv(relay.SOCKS_ENV, "env-proxy:1080")
    assert relay.route_label() == "socks5://env-proxy:1080"


def test_route_label_hides_credentials():
    assert relay.route_label("alice:s3cr3t@gate:1080") == "socks5://gate:1080"


# --------------------------------------------------------------------------- #
# connect：无认证
# --------------------------------------------------------------------------- #
def test_connect_without_auth_tunnels_data():
    with FakeSocks() as socks:
        conn = relay.connect("203.0.113.9", 443, timeout=5, spec=socks.spec)
        try:
            conn.sendall(b"hello")
            assert conn.recv(5) == b"hello"
        finally:
            conn.close()
        assert socks.seen_methods == [0x00]
        assert socks.seen_target == (1, "203.0.113.9", 443)


def test_connect_encodes_domain_target():
    """目标不是字面 IP 时走 ATYP=3，让中转去解析。"""
    with FakeSocks() as socks:
        conn = relay.connect("api.example.com", 8443, timeout=5, spec=socks.spec)
        conn.close()
        assert socks.seen_target == (3, "api.example.com", 8443)


def test_connect_uses_env_when_spec_omitted(monkeypatch):
    with FakeSocks() as socks:
        monkeypatch.setenv(relay.SOCKS_ENV, socks.spec)
        conn = relay.connect("203.0.113.9", 443, timeout=5)
        conn.close()
        assert socks.seen_target == (1, "203.0.113.9", 443)


def test_connect_explicit_direct_ignores_env(monkeypatch):
    """显式传 spec="" 时按直连处理 —— 不受环境变量影响。"""
    with socket.socket() as echo:
        echo.bind(("127.0.0.1", 0))
        echo.listen(1)
        echo.settimeout(5)
        monkeypatch.setenv(relay.SOCKS_ENV, "127.0.0.1:1")   # 故意指向必然连不上的端口
        accepted = []

        def _accept():
            c, _ = echo.accept()
            accepted.append(c)

        t = threading.Thread(target=_accept, daemon=True)
        t.start()
        conn = relay.connect("127.0.0.1", echo.getsockname()[1], timeout=5, spec="")
        try:
            t.join(5)
            assert accepted
        finally:
            conn.close()
            for c in accepted:
                c.close()


# --------------------------------------------------------------------------- #
# connect：认证
# --------------------------------------------------------------------------- #
def test_connect_sends_credentials():
    with FakeSocks(method=0x02, expect_user="alice", expect_pass="s3cr3t") as socks:
        spec = "alice:s3cr3t@127.0.0.1:%d" % socks.port
        conn = relay.connect("203.0.113.9", 443, timeout=5, spec=spec)
        try:
            conn.sendall(b"ok")
            assert conn.recv(2) == b"ok"
        finally:
            conn.close()
        assert socks.seen_methods == [0x00, 0x02]
        assert socks.seen_auth == ("alice", "s3cr3t")


def test_connect_rejected_credentials():
    with FakeSocks(method=0x02, expect_user="alice", expect_pass="right") as socks:
        spec = "alice:wrong@127.0.0.1:%d" % socks.port
        with pytest.raises(relay.RelayError, match="拒绝账号密码"):
            relay.connect("203.0.113.9", 443, timeout=5, spec=spec)


def test_connect_server_demands_auth_but_none_configured():
    """中转只接受账号密码、而我们没配：必须明确报出来。"""
    with FakeSocks(method=0x02, expect_user="alice", expect_pass="x") as socks:
        with pytest.raises(relay.RelayError, match="不接受我们的认证方式"):
            relay.connect("203.0.113.9", 443, timeout=5, spec=socks.spec)
        assert socks.seen_methods == [0]


# --------------------------------------------------------------------------- #
# connect：失败路径
# --------------------------------------------------------------------------- #
def test_connect_maps_rep_code_to_message():
    with FakeSocks(rep=0x05) as socks:
        with pytest.raises(relay.RelayError, match="连接被拒"):
            relay.connect("203.0.113.9", 443, timeout=5, spec=socks.spec)


def test_connect_unreachable_proxy_raises():
    """指向一个没人监听的回环端口：必须是明确的 RelayError，不能静默退回直连。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(relay.RelayError, match="连不上 SOCKS 上游"):
        relay.connect("203.0.113.9", 443, timeout=2, spec="127.0.0.1:%d" % port)


def test_connect_rejects_non_socks_reply():
    """中转回的不是 SOCKS5（比如是个 HTTP 端口）：首字节不对就要报出来。"""
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        srv.settimeout(5)
        port = srv.getsockname()[1]

        def _serve():
            c, _ = srv.accept()
            with c:
                c.recv(16)
                c.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        with pytest.raises(relay.RelayError, match="不是 SOCKS5"):
            relay.connect("203.0.113.9", 443, timeout=5, spec="127.0.0.1:%d" % port)
        t.join(5)


def test_connect_rejects_truncated_reply():
    """中转握手半途断开：报「提前断开」，不要卡住。"""
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        srv.settimeout(5)
        port = srv.getsockname()[1]

        def _serve():
            c, _ = srv.accept()
            with c:
                c.recv(16)
                c.sendall(b"\x05\x00")       # 只回方法选择，然后关

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        with pytest.raises(relay.RelayError, match="提前断开"):
            relay.connect("203.0.113.9", 443, timeout=5, spec="127.0.0.1:%d" % port)
        t.join(5)


def test_connect_rejects_unknown_atyp_reply():
    """回复里的 BND.ATYP 我们不认识 → 明确报错（否则会把后续数据当协议头读掉）。"""
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        srv.settimeout(5)
        port = srv.getsockname()[1]

        def _serve():
            c, _ = srv.accept()
            with c:
                c.recv(2)
                c.recv(8)
                c.sendall(b"\x05\x00")
                c.recv(16)
                c.sendall(b"\x05\x00\x00\x09")

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        with pytest.raises(relay.RelayError, match="地址类型未知"):
            relay.connect("203.0.113.9", 443, timeout=5, spec="127.0.0.1:%d" % port)
        t.join(5)


# --------------------------------------------------------------------------- #
# 配置接线：default_profile → validate → EngineSpec → Mod
# --------------------------------------------------------------------------- #
def test_default_profile_ships_socks_off():
    from hd2proxy.engine import config

    assert config.DEFAULT_PROFILE["proxy"]["socks"] == ""


def test_profile_socks_reaches_engine_spec():
    from hd2proxy.engine import config

    profile = config.default_profile()
    profile["proxy"]["socks"] = "127.0.0.1:1080"
    doc, _warnings, _errors = config.validate(profile)
    assert doc["proxy"]["socks"] == "127.0.0.1:1080"      # 校验不丢这个键
    assert config.to_engine_spec(doc).socks == "127.0.0.1:1080"


def test_engine_spec_socks_defaults_to_empty():
    from hd2proxy.engine import config

    assert config.to_engine_spec(config.default_profile()).socks == ""


def test_mod_reads_socks_from_config():
    from hd2proxy.engine.model import Mod

    mod = Mod({"host": "api.example.com", "socks": "127.0.0.1:1080"}, {})
    assert mod.socks == "127.0.0.1:1080"
    assert Mod({"host": "api.example.com"}, {}).socks is None
