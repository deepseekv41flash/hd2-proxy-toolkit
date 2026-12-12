"""上游运输：直连，或经 SOCKS5 中转 —— 只换「怎么建 TCP」，不动协议语义。

## 为什么要有这个开关

2026-12-12 在同一台机器、同一个端点上实测（items = 577 KB）：

| 路线 | 用时 | 吞吐 |
|---|---|---|
| 本机直连 HD2 API | 53.7 s | 10.5 KB/s |
| 本机 → 近端跳板机（32 ms）→ HD2 | 2.14 s | 263 KB/s |
| 跳板机自己直连 HD2 | 2.2 s | 261 KB/s |

旁证指向「持续传输质量」而不是任何一端：10 次 TCP `connect` 里有 2 次耗掉 1.3 s / 2.3 s
（SYN 重传），而吞吐恰好停在 `2 个 MSS / RTT` —— 拥塞窗口塌陷的特征值。同一台机器换个
出口就恢复满速，所以这里只做一件事：把 `socket.create_connection` 换成走 SOCKS5。

**失败一律抛 `RelayError`，不静默退回直连。** 否则「配了中转却仍然慢」会变成查不出来的
幽灵问题 —— 要么明确走中转，要么明确报错。

## 怎么配

两种写法等价，`spec` 参数优先（便于测试）：

* `config.json`：`{"socks": "127.0.0.1:1080"}`
* 环境变量：`HD2PROXY_SOCKS=127.0.0.1:1080`

支持 `host:port` / `user:pass@host:port` / `socks5://…` / `socks5h://…`。
含账号时按 RFC 1929 认证；不含时就只做无认证子协商。

目标地址由调用方给出（上游 IP 已由 DoH 解析并校验过非回环），这里**不再二次解析** ——
`socks5h` 前缀只是沿用习惯写法，语义与 `socks5` 相同。
"""

from __future__ import annotations

import os
import socket

SOCKS_ENV = "HD2PROXY_SOCKS"
DEFAULT_TIMEOUT = 20.0

_ATYP_IPV4 = 1
_ATYP_DOMAIN = 3
_ATYP_IPV6 = 4

_METHOD_NONE = 0x00
_METHOD_USERPASS = 0x02
_METHOD_REJECT = 0xFF

_REP_TEXT = {
    0x01: "SOCKS 服务器内部错误",
    0x02: "规则不允许该连接",
    0x03: "网络不可达",
    0x04: "主机不可达",
    0x05: "连接被拒",
    0x06: "TTL 过期",
    0x07: "不支持该命令",
    0x08: "不支持该地址类型",
}


class RelayError(RuntimeError):
    """中转失败：配置写错 / 连不上中转 / 握手被拒 / 目标不可达。"""


class SocksSpec:
    """一个 SOCKS5 上游：中转地址 + 可选账号。"""

    __slots__ = ("host", "port", "username", "password")

    def __init__(self, host, port, username=None, password=None):
        self.host = host
        self.port = port
        self.username = username
        self.password = password

    @property
    def needs_auth(self):
        return self.username is not None

    def label(self):
        """可安全写进日志/界面的写法（不含口令）。"""
        return "%s:%d" % (self.host, self.port)

    def __repr__(self):
        return "SocksSpec(%r)" % self.label()

    def __eq__(self, other):
        if not isinstance(other, SocksSpec):
            return NotImplemented
        return (self.host, self.port, self.username, self.password) == (
            other.host, other.port, other.username, other.password)


_SCHEMES = ("socks5h://", "socks5://", "socks://")


def parse_spec(spec):
    """`"host:port"` / `"user:pass@host:port"` / 带 scheme → `SocksSpec`。"""
    if isinstance(spec, SocksSpec):
        return spec
    text = (spec or "").strip()
    if not text:
        raise RelayError("SOCKS 上游为空：%r" % (spec,))
    low = text.lower()
    for prefix in _SCHEMES:
        if low.startswith(prefix):
            text = text[len(prefix):]
            break
    creds = None
    if "@" in text:
        creds, text = text.rsplit("@", 1)
    host, sep, port_text = text.rpartition(":")
    if not sep:
        raise RelayError("SOCKS 上游要写成 host:port（收到 %r）" % (spec,))
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host:
        raise RelayError("SOCKS 上游缺少主机（收到 %r）" % (spec,))
    try:
        port = int(port_text)
    except (TypeError, ValueError):
        raise RelayError("SOCKS 上游端口不是数字：%r" % (spec,)) from None
    if not 1 <= port <= 65535:
        raise RelayError("SOCKS 上游端口越界：%d" % port)
    username = password = None
    if creds is not None:
        # 有 "@" 就必须有账号；`@host:port`（空账号）是写错，不是「不带认证」
        username, _, password = creds.partition(":")
        if not username:
            raise RelayError("SOCKS 上游账号为空（收到 %r）" % (spec,))
        if len(username.encode("utf-8")) > 255 or len(password.encode("utf-8")) > 255:
            raise RelayError("SOCKS 上游账号/口令超过 255 字节")
    return SocksSpec(host, port, username, password)


def route_label(spec=None):
    """当前运输路线（不含口令），给启动日志与 `/status` 用。

    **不抛异常**：`/status` 不能因为配置写错就整个挂掉 —— 写错这件事本身要作为信息显示出来。
    """
    try:
        resolved = _resolve(spec)
    except RelayError as e:
        return "invalid(%s)" % e
    return "direct" if resolved is None else "socks5://%s" % resolved.label()


def _resolve(spec):
    """`spec` 参数优先，其次环境变量；都没有 → None（直连）。

    语义分工（刻意区分，免得「想强制直连」被环境变量顶掉）：
      * ``None`` → 没指定，去看 ``HD2PROXY_SOCKS``；
      * ``""``   → 显式直连，**不看**环境变量。
    """
    if spec is None:
        spec = os.environ.get(SOCKS_ENV) or None
    if not spec:
        return None
    return parse_spec(spec)


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except ConnectionError:
            # Windows 上对端关闭常常抛 ConnectionAborted/ResetError 而不是返回 b""。
            # 统一成「提前断开」——否则同一件事在不同平台给出两种说法。
            raise RelayError("SOCKS 上游提前断开（还差 %d 字节）" % (n - len(buf))) from None
        if not chunk:
            raise RelayError("SOCKS 上游提前断开（还差 %d 字节）" % (n - len(buf)))
        buf += chunk
    return buf


def _encode_target(target):
    """目标地址 → `(ATYP, 线上格式的地址字节)`。优先按字面 IP，否则当域名。

    注意：域名形式的地址字节**含 1 字节长度前缀**（RFC 1928 §4）—— 少了它，对端会把
    域名首字符当长度去解析，然后一直等后续字节，表现为双方互等直到超时。
    """
    try:
        return _ATYP_IPV4, socket.inet_pton(socket.AF_INET, target)
    except OSError:
        pass
    try:
        return _ATYP_IPV6, socket.inet_pton(socket.AF_INET6, target)
    except OSError:
        pass
    try:
        raw = str(target).encode("idna")
    except UnicodeError as e:
        raise RelayError("目标域名无法编码：%r（%s）" % (target, e)) from None
    if not raw or len(raw) > 255:
        raise RelayError("目标域名长度非法：%r" % (target,))
    return _ATYP_DOMAIN, bytes([len(raw)]) + raw


def _negotiate(sock, cfg, target, port):
    """在已连上的 `sock` 上完成 SOCKS5 握手（含 RFC 1929 认证）。"""
    methods = b"\x00\x02" if cfg.needs_auth else b"\x00"
    sock.sendall(b"\x05" + bytes([len(methods)]) + methods)
    head = _recv_exact(sock, 2)
    if head[0] != 5:
        raise RelayError("SOCKS 上游回的不是 SOCKS5（首字节 0x%02x）" % head[0])
    method = head[1]
    if method == _METHOD_REJECT:
        raise RelayError("SOCKS 上游不接受我们的认证方式（%s）"
                         % ("账号密码" if cfg.needs_auth else "无认证"))
    if method == _METHOD_USERPASS:
        if not cfg.needs_auth:
            raise RelayError("SOCKS 上游要求账号密码，但配置里没有")
        user = cfg.username.encode("utf-8")
        password = (cfg.password or "").encode("utf-8")
        sock.sendall(b"\x01" + bytes([len(user)]) + user
                     + bytes([len(password)]) + password)
        status = _recv_exact(sock, 2)
        if status[1] != 0:
            raise RelayError("SOCKS 上游拒绝账号密码（status=%d）" % status[1])
    elif method != _METHOD_NONE:
        raise RelayError("SOCKS 上游选了不支持的认证方式 0x%02x" % method)

    atyp, addr = _encode_target(target)
    sock.sendall(b"\x05\x01\x00" + bytes([atyp]) + addr + int(port).to_bytes(2, "big"))
    reply = _recv_exact(sock, 4)
    if reply[0] != 5:
        raise RelayError("SOCKS 上游回复版本异常：0x%02x" % reply[0])
    if reply[1] != 0:
        raise RelayError("SOCKS 上游拒绝连接 %s:%d —— %s"
                         % (target, port,
                            _REP_TEXT.get(reply[1], "rep=%d" % reply[1])))
    # 把 BND.ADDR + BND.PORT 读掉，让调用方拿到的流就是纯载荷
    if reply[3] == _ATYP_IPV4:
        _recv_exact(sock, 4 + 2)
    elif reply[3] == _ATYP_IPV6:
        _recv_exact(sock, 16 + 2)
    elif reply[3] == _ATYP_DOMAIN:
        _recv_exact(sock, _recv_exact(sock, 1)[0] + 2)
    else:
        raise RelayError("SOCKS 上游回复的地址类型未知：%d" % reply[3])


def connect(target, port, timeout=DEFAULT_TIMEOUT, spec=None):
    """建一条到 `(target, port)` 的连接：没配中转就直连，配了就走 SOCKS5。"""
    cfg = _resolve(spec)
    if cfg is None:
        return socket.create_connection((target, port), timeout=timeout)
    try:
        sock = socket.create_connection((cfg.host, cfg.port), timeout=timeout)
    except OSError as e:
        raise RelayError("连不上 SOCKS 上游 %s：%r" % (cfg.label(), e)) from None
    try:
        sock.settimeout(timeout)
        _negotiate(sock, cfg, target, int(port))
        return sock
    except RelayError:
        sock.close()
        raise
    except OSError as e:
        sock.close()
        raise RelayError("与 SOCKS 上游 %s 通信失败：%r" % (cfg.label(), e)) from None
