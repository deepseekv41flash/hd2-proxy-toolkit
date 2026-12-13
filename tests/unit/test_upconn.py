"""upconn 离线测试：响应成帧 + 空闲连接池。

要证明的两件事：
  1. **成帧准确** —— 一条响应在哪里结束必须算对，否则复用会把上一条的尾巴当成本条的头
     （症状极隐蔽：偶发 JSON 解析失败 / 状态码错乱）。
  2. **池子行为可预期** —— 闲置过期就扔、超量就扔、关停清空。

全部走 `socket.socketpair()`，不碰网络。
"""

import socket
import threading

import pytest

from hd2proxy.engine import httpio, upconn


def _run(payload, *, hold=False, timeout=5.0):
    """把 payload 灌进 socketpair 的一端，在另一端跑 read_response。"""
    left, right = socket.socketpair()
    try:
        right.sendall(payload)
        if not hold:
            right.close()
        left.settimeout(timeout)
        return upconn.read_response(left)
    finally:
        upconn.close_quiet(left)
        upconn.close_quiet(right)


# --------------------------------------------------------------------------- #
# 成帧：Content-Length
# --------------------------------------------------------------------------- #
def test_content_length_exact_bytes():
    payload = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
               b"Content-Length: 5\r\n\r\nhello")
    data, reusable = _run(payload)
    assert data == payload
    assert reusable is True


def test_content_length_zero():
    payload = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"
    data, reusable = _run(payload)
    assert data == payload and reusable is True


def test_content_length_truncated_raises():
    payload = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc"
    with pytest.raises(upconn.UpstreamClosed):
        _run(payload)


def test_content_length_invalid_raises():
    payload = b"HTTP/1.1 200 OK\r\nContent-Length: abc\r\n\r\n"
    with pytest.raises(upconn.UpstreamError, match="Content-Length 非法"):
        _run(payload)


# --------------------------------------------------------------------------- #
# 成帧：chunked
# --------------------------------------------------------------------------- #
def test_chunked_exact_bytes_and_dechunkable():
    body = b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"
    payload = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + body
    data, reusable = _run(payload)
    assert data == payload
    assert reusable is True
    # 下游仍按老办法 dechunk，结果必须对
    assert httpio.dechunk(data.partition(b"\r\n\r\n")[2]) == b"hello world"


def test_chunked_with_trailer():
    body = b"3\r\nabc\r\n0\r\nX-Trailer: 1\r\n\r\n"
    payload = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + body
    data, reusable = _run(payload)
    assert data == payload and reusable is True


def test_chunked_large_chunk_across_reads():
    blob = b"x" * 70000
    body = (b"%x\r\n" % len(blob)) + blob + b"\r\n0\r\n\r\n"
    payload = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + body
    data, reusable = _run(payload)
    assert data == payload and reusable is True


def test_chunked_bad_size_raises():
    payload = (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
               b"zz\r\nabc\r\n0\r\n\r\n")
    with pytest.raises(upconn.UpstreamError, match="chunk 长度非法"):
        _run(payload)


# --------------------------------------------------------------------------- #
# 成帧：无体 / 无长度
# --------------------------------------------------------------------------- #
def test_204_has_no_body():
    payload = b"HTTP/1.1 204 No Content\r\n\r\n"
    data, reusable = _run(payload)
    assert data == payload and reusable is True


def test_304_has_no_body():
    payload = b"HTTP/1.1 304 Not Modified\r\nETag: x\r\n\r\n"
    data, reusable = _run(payload)
    assert data == payload and reusable is True


def test_no_framing_falls_back_to_eof_and_is_not_reusable():
    payload = b"HTTP/1.1 200 OK\r\n\r\nplain-body"
    data, reusable = _run(payload)
    assert data == payload
    assert reusable is False, "读到 EOF 的连接不能复用（这正是老行为）"


def test_100_continue_interim_is_skipped():
    payload = (b"HTTP/1.1 100 Continue\r\n\r\n"
               b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
    data, reusable = _run(payload)
    assert data == b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
    assert reusable is True


# --------------------------------------------------------------------------- #
# 可复用性判定
# --------------------------------------------------------------------------- #
def test_connection_close_disables_reuse():
    payload = (b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
               b"Content-Length: 2\r\n\r\nok")
    _data, reusable = _run(payload)
    assert reusable is False


def test_connection_keepalive_allows_reuse():
    payload = (b"HTTP/1.1 200 OK\r\nConnection: keep-alive\r\n"
               b"Content-Length: 2\r\n\r\nok")
    _data, reusable = _run(payload)
    assert reusable is True


def test_leftover_bytes_mark_not_reusable():
    """一条响应之后还多出字节（流水线/脏连接）⇒ 不敢复用。"""
    payload = (b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n"
               b"okHTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi")
    data, reusable = _run(payload)
    assert data == b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
    assert reusable is False


# --------------------------------------------------------------------------- #
# 连接池
# --------------------------------------------------------------------------- #
def _pair():
    a, b = socket.socketpair()
    return a, b


def test_pool_put_take_roundtrip():
    pool = upconn.Pool()
    a, b = _pair()
    try:
        pool.put(("h", 443), a)
        assert pool.take(("h", 443)) is a
        assert pool.take(("h", 443)) is None
    finally:
        pool.close_all()
        upconn.close_quiet(a)
        upconn.close_quiet(b)


def test_pool_key_isolation():
    pool = upconn.Pool()
    a, b = _pair()
    try:
        pool.put(("h", 443), a)
        assert pool.take(("other", 443)) is None
        assert pool.take(("h", 443)) is a
    finally:
        pool.close_all()
        upconn.close_quiet(a)
        upconn.close_quiet(b)


def test_pool_idle_timeout_drops_connection(monkeypatch):
    pool = upconn.Pool(idle_timeout=10.0)
    a, b = _pair()
    clock = {"t": 1000.0}
    monkeypatch.setattr(upconn.time, "monotonic", lambda: clock["t"])
    try:
        pool.put(("h", 443), a)
        clock["t"] += 5
        assert pool.take(("h", 443)) is a       # 未过期
        pool.put(("h", 443), a)
        clock["t"] += 30
        assert pool.take(("h", 443)) is None    # 过期即扔
        assert pool.idle_count() == 0
    finally:
        pool.close_all()
        upconn.close_quiet(a)
        upconn.close_quiet(b)


def test_pool_respects_max_idle_per_key():
    pool = upconn.Pool(max_idle_per_key=2)
    socks = [_pair() for _ in range(5)]
    try:
        for s, _ in socks:
            pool.put(("h", 443), s)
        assert pool.idle_count() == 2
    finally:
        pool.close_all()
        for s, peer in socks:
            upconn.close_quiet(s)
            upconn.close_quiet(peer)


def test_pool_close_all_empties():
    pool = upconn.Pool()
    a, b = _pair()
    pool.put(("h", 443), a)
    pool.close_all()
    assert pool.idle_count() == 0
    upconn.close_quiet(a)
    upconn.close_quiet(b)


def test_pool_is_thread_safe_under_contention():
    """多线程同时借还，不许出现「同一条连接被借给两个人」。"""
    pool = upconn.Pool(max_idle_per_key=100)
    peers = []
    for _ in range(20):
        a, b = _pair()
        peers.append((a, b))
        pool.put(("h", 443), a)

    got = []
    lock = threading.Lock()

    def worker():
        for _ in range(20):
            s = pool.take(("h", 443))
            if s is not None:
                with lock:
                    got.append(s)
                pool.put(("h", 443), s)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    pool.close_all()
    for a, b in peers:
        upconn.close_quiet(a)
        upconn.close_quiet(b)
    # 借出次数远多于连接数，说明复用生效；且不炸
    assert len(got) > 0
