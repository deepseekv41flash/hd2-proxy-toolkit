"""上游连接复用（keep-alive）：响应成帧 + 空闲连接池。

## 为什么要有它

2026-12-13 实测（同一台机器、275 ms RTT、同一个 WarId 小请求）：

| 方式 | 10 个请求总耗时 | 每请求 |
|---|---|---|
| 每请求新建 TCP+TLS | 8.39 s | **0.84 s** |
| 复用一条连接 | 3.28 s（首 0.84 + 9×0.27） | **0.27 s**（稳态） |

N 个请求：新建 `0.84N`，复用 `0.84 + 0.27(N-1)`。N=20 → 16.8 s vs 5.97 s；
N=40 → 33.6 s vs 11.4 s。坏时段每请求会翻到 1.45 s，省得更多。

原来的实现是「发 `Connection: close`，然后一直 `recv` 到 EOF」—— 那条路**不可能复用**，
因为「读到 EOF」本身就把连接用废了。要复用就必须知道**一条响应在哪里结束**，
也就是按 `Content-Length` / `chunked` 成帧。本模块就干这两件事。

## 边界

* 只处理本项目会遇到的 HTTP/1.1：`Content-Length`、`chunked`、无体响应（204/304/1xx），
  以及兜底的「两个都没有 → 读到 EOF」（这种**不可复用**，与旧行为等价）。
* 响应体**原样返回**（chunked 不拆），下游 `httpio.dechunk` / 改写的逻辑一行不用改。
* 池子只负责「借出/归还」，不猜重试策略：借来的空闲连接可能已经被服务器关掉，
  这时第一次收发会失败，**由调用方换新连接重试一次**（新连接失败就是真失败，
  不能盲目重发，否则 PUT/POST 可能被执行两次）。
"""

import threading
import time

from . import httpio
from .logutil import log

MAX_HEAD = 1 << 20          # 响应头上限 1 MiB
MAX_BODY = 64 << 20         # 响应体上限 64 MiB（与 httpio 的 8 MiB 上限是两回事：这里只是防跑飞）


class UpstreamError(RuntimeError):
    """上游响应不成形：头超长、chunk 长度非法、体超限、帧不完整。"""


class UpstreamClosed(UpstreamError):
    """读到 EOF。对**复用的**空闲连接来说，这通常意味着「服务器已经把它关了」。"""


def close_quiet(sock):
    """关掉一个 socket，吞掉所有异常（清理路径上不该再抛）。"""
    try:
        sock.close()
    except Exception:
        pass


def _recv_more(sock, buf):
    chunk = sock.recv(65536)
    if not chunk:
        raise UpstreamClosed("对端关闭（已读 %d 字节）" % len(buf))
    return buf + chunk


def _read_head(sock, data):
    """读到 ``\\r\\n\\r\\n`` 为止，返回 (data, 头结束位置)。"""
    while True:
        idx = data.find(b"\r\n\r\n")
        if idx >= 0:
            return data, idx
        if len(data) > MAX_HEAD:
            raise UpstreamError("响应头超过 %d 字节" % MAX_HEAD)
        data = _recv_more(sock, data)


def _status_of(first):
    parts = (first or "").split(" ")
    try:
        return int(parts[1])
    except (IndexError, ValueError):
        return 0


def _keepalive_ok(hdrs):
    return "close" not in (hdrs.get("connection", "") or "").lower()


def _find_chunked_end(sock, data, pos):
    """从 ``pos`` 开始跳 chunk，返回 (结束位置, 最新的 data)。"""
    while True:
        idx = data.find(b"\r\n", pos)
        while idx < 0:
            data = _recv_more(sock, data)
            idx = data.find(b"\r\n", pos)
        try:
            size = int(bytes(data[pos:idx]).split(b";")[0], 16)
        except ValueError:
            raise UpstreamError("chunk 长度非法：%r" % bytes(data[pos:idx])[:24]) from None
        if size == 0:
            # 终止块：`0\r\n` 之后可能带 trailer，直到一个空行
            scan = idx + 2
            while True:
                if data[scan:scan + 2] == b"\r\n":
                    return scan + 2, data
                nxt = data.find(b"\r\n", scan)
                if nxt < 0:
                    data = _recv_more(sock, data)
                    continue
                scan = nxt + 2
        need = idx + 2 + size + 2
        while len(data) < need:
            data = _recv_more(sock, data)
        if need > MAX_HEAD + MAX_BODY:
            raise UpstreamError("响应体超过上限")
        pos = need


def read_response(sock):
    """从 `sock` 上读**一条完整响应**，返回 ``(原始字节, 是否可复用)``。

    原始字节 = 头 + 空行 + 体（chunked 保持原样）。调用方仍按老办法用空行切分即可
    —— 与旧的「读到 EOF」相比，这里唯一的差别是**只返回一条响应**，不多不少。
    """
    data = b""
    while True:
        data, idx = _read_head(sock, data)
        head = data[:idx]
        first, hdrs = httpio.parse_headers(head)
        status = _status_of(first)
        body_start = idx + 4
        if 100 <= status < 200:
            # 中间响应（如 100-continue）没有体：丢掉，继续读真正的响应。
            # 我们不发 Expect，所以通常见不到；见到也不能把它当成最终响应。
            data = data[body_start:]
            continue
        break

    te = (hdrs.get("transfer-encoding") or "").lower()
    if status in (204, 304) or status == 205:
        end = body_start
        reusable = _keepalive_ok(hdrs)
    elif "chunked" in te:
        end, data = _find_chunked_end(sock, data, body_start)
        reusable = _keepalive_ok(hdrs)
    elif hdrs.get("content-length") not in (None, ""):
        try:
            need = int(hdrs["content-length"])
        except ValueError:
            raise UpstreamError("Content-Length 非法：%r" % hdrs["content-length"]) from None
        if need < 0 or need > MAX_BODY:
            raise UpstreamError("Content-Length 越界：%d" % need)
        end = body_start + need
        while len(data) < end:
            data = _recv_more(sock, data)
        reusable = _keepalive_ok(hdrs)
    else:
        # 无长度、非 chunked：只能读到 EOF（这就是老行为）。读完连接就废了。
        log("upstream 响应既无 Content-Length 也无 chunked → 退化为读到 EOF（该连接不复用）")
        while True:
            try:
                data = _recv_more(sock, data)
            except UpstreamClosed:
                break
        end = len(data)
        reusable = False

    if len(data) > end:
        # 多读到的字节说明对端在我们没发请求时又发了东西（流水线/脏连接）——不能复用。
        reusable = False
    return data[:end], reusable


class Pool:
    """按 key 复用**空闲**上游连接。线程安全。

    `key` 由调用方给（本项目用 host/port/socks/upstream_test 拼），
    **故意不含解析出来的 IP**：GSLB 每 30–90 s 换一次答案，但已经建立的连接
    连着哪个后端都一样能用（2026-12-13 实测四个后端同速）。带上 IP 会让复用永远落空。
    """

    def __init__(self, idle_timeout=60.0, max_idle_per_key=4):
        self._lock = threading.Lock()
        self._idle = {}
        self.idle_timeout = idle_timeout
        self.max_idle_per_key = max_idle_per_key

    def take(self, key):
        """借一条空闲连接；没有可用的就返回 None。"""
        now = time.monotonic()
        with self._lock:
            bucket = self._idle.get(key)
            while bucket:
                sock, used_at = bucket.pop()
                if now - used_at <= self.idle_timeout:
                    return sock
                close_quiet(sock)          # 闲置太久：当作可能已被对端关掉，直接扔
            return None

    def put(self, key, sock):
        """归还一条可继续用的连接。"""
        with self._lock:
            bucket = self._idle.setdefault(key, [])
            if len(bucket) >= self.max_idle_per_key:
                close_quiet(sock)
                return
            bucket.append((sock, time.monotonic()))

    def close_all(self):
        with self._lock:
            for bucket in self._idle.values():
                for sock, _ in bucket:
                    close_quiet(sock)
            self._idle.clear()

    def idle_count(self):
        with self._lock:
            return sum(len(b) for b in self._idle.values())
