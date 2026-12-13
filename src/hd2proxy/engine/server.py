"""TLS MITM 代理服务（M1：从 legacy_proxy.py 拆出 + 控制面接入）。

三个动作（与原实现一致）：

    游戏 --TLS--> 本机 listen_ip:443（自签 CA 签发叶子）
                    │ ① 按路径命中钩子 → 解析 JSON → 增改字段 → 重发（去掉 Content-Length/Encoding）
                    │ ② 其余原样透传（passthrough 模式两个都跳过）
                    └--TLS--> 官方 API（DNS-over-HTTPS 解析上游，绕开 hosts）

M1 新增：
  * `spec=`：schema v2 profile 归一化后的显式配置；None = 退回研究线旧行为（读 env / runtime/*.json）；
  * 控制 API（control.py）：127.0.0.1 + token，供 GUI/CLI 读状态、热改配置；
  * 启动前自动续证（certs.ensure_session）。
"""

import argparse
import hashlib
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
from pathlib import Path

from . import (certs, content_watch, diagnostics, hosts as hosts_mod, httpio, logutil,
                 model, paths, relay, sysprobe, unlock_all, upconn, upstream)
from .active_save import ActiveSave
from .hooks import achievements as achievements_hook
from .hooks import capture, inventory, items, progression, stats as stats_hook, warinfo
from .hooks import consume as consume_hook
from .hooks import customize_put as customize_put_hook
from .hooks import purchase as purchase_hook
from .logutil import log, log_throttled, rotate_logs
from .model import Mod, resolve_plan, rewrite_status


def _safe_json(raw):
    """尽量把请求体解析成 dict（备份 / 日志用；失败返回 None）。"""
    try:
        doc = json.loads(bytes(raw).decode("utf-8", "replace"))
        return doc if isinstance(doc, dict) else None
    except Exception:                             # noqa: BLE001
        return None


def _fix_req_headers(lines, new_len):
    """请求侧头修正：去掉原 Content-Length/Transfer-Encoding，换成新的 Content-Length。

    返回 ``(lines, ok)``；若原请求带 ``Transfer-Encoding``（分块），返回 ok=False ——
    调用方据此放弃改写并按原样转发（fail-open：分块请求我们手里是 dechunk 过的 body）。
    """
    out, has_te = [], False
    for line in lines:
        low = line.lower()
        if low.startswith(b"content-length:"):
            continue
        if low.startswith(b"transfer-encoding:"):
            has_te = True
            continue
        out.append(line)
    if has_te:
        return lines, False
    out.append(b"Content-Length: %d" % int(new_len))
    return out, True


# ==== Proxy 类（自 M0 legacy_proxy.py 逐字抽取；仅钩子调用点与控制面接入处改动） ====
def _log_customize(spec):
    """启动/热重载时打印「改装显示改写（响应侧）」的开关状态。

    为什么要打：这个能力会改写**客户端看到的**改装数据，配错一次就能把某把枪的配装显示清空
    （2026-12-02 真实发生过）。所以"运行中的引擎到底有没有开它"必须一眼可见。
    """
    if spec is None:
        return
    cfg = getattr(spec, "customize", None)
    if not (isinstance(cfg, dict) and cfg.get("enabled")):
        log("改装显示改写（响应侧）：未启用")
        return
    parts = []
    for edit in cfg.get("edits") or []:
        if not isinstance(edit, dict):
            continue
        slots = ", ".join("槽%s→%s" % (k, v) for k, v in (edit.get("slots") or {}).items())
        base = edit.get("baseSlots")
        parts.append("mixId=%s %s%s" % (edit.get("mixId"), slots,
                                        "" if base else "（无 baseSlots，不会新建 preset）"))
    log("改装显示改写（响应侧）：已启用 %d 条目标 —— %s" % (len(parts), "；".join(parts) or "(空)"),
        audit=True)


def _log_customize_put(spec):
    """启动/热重载时把「改装写入（请求侧）」的开关状态写进日志。

    为什么必须打：这个能力写的是**服务端存档**，出问题时第一件事就是确认
    "运行中的引擎到底有没有开这个开关"。只写进 profile 文件不够 ——
    控制面 `/config` 读的是磁盘文件，不反映已加载的 spec。
    """
    if spec is None:
        return
    cfg = getattr(spec, "customize_put", None)
    if not (isinstance(cfg, dict) and cfg.get("enabled")):
        log("改装写入（请求侧 PUT）：未启用")
        return
    parts = []
    for edit in cfg.get("edits") or []:
        if not isinstance(edit, dict):
            continue
        if edit.get("clearPresets"):
            parts.append("mixId=%s 清空预设" % edit.get("mixId"))
            continue
        slots = ", ".join("槽%s→0x%08X(%s)" % (k, int(v), v)
                          for k, v in (edit.get("slots") or {}).items())
        parts.append("mixId=%s %s" % (edit.get("mixId"), slots))
    log("改装写入（请求侧 PUT）：已启用 %d 条目标 —— %s"
        % (len(parts), "；".join(parts) or "(空)"), audit=True)


def _log_unlock_all(spec):
    """「一键解锁全部物品」的规格日志（启动 / 热重载各打一次，不随请求刷屏）。"""
    inv = getattr(spec, "inventory", None) or {}
    st = inv.get("unlockAll")
    if not isinstance(st, dict) or not st.get("enabled"):
        return
    scope = ",".join(st.get("scope") or [])
    _lv = st.get("level")
    _xp = st.get("xp")
    log("一键解锁全部物品（仅本机视图）：运行时按客户端目录展开 + 舰船模块 6 条包等级置满"
        " + 可改装武器补空槽改装条目 + 战团条目全按已领取"
        + (" + 账号等级补到 %s 级（%s 经验；武器改装在 10 级解锁）"
           % (_lv, _xp) if _xp else "") + "%s"
        % (("；范围 " + scope) if scope else ""), audit=True)
    try:
        from . import unlock_all as _ua
        n = len(_ua.seasonpass_items())
    except Exception:
        n = 0
    if n:
        log("一键解锁：战团领取名单 %d 条（军械库解锁态看这份名单；"
            "客户端本次会话从 /api/SeasonPass 学到的新战团会落盘，下次会话生效）" % n,
            audit=True)


def _header_fingerprint(hdrs):
    """请求头**指纹**：只出「名字:值长度:值sha8」，**绝不出原值**。

    用途：判定签名/时间戳/nonce 藏在哪个头里 —— 但不让会话 token 落进日志。
    """
    parts = []
    for name in sorted(hdrs or {}):
        val = str(hdrs.get(name) or "")
        try:
            digest = hashlib.sha256(val.encode("utf-8", "replace")).hexdigest()[:8]
        except Exception:                 # noqa: BLE001
            digest = "????????"
        parts.append("%s:%d:%s" % (name, len(val), digest))
    return ", ".join(parts)


def stamp_identity_header(lines, ident, has_account=False):
    """v0.7.0：给上游请求补身份头（自建服按玩家分档用）。

    ``ident`` = ``ActiveSave.identity_header()`` 的 ``(value, source)`` 或 None。
    客户端自己的 lobby 请求已带 ``X-HD2-Account`` 时 ``has_account=True`` → 不重复加（多值头会让服务端取错）。
    纯函数：不改入参，返回新列表。
    """
    if not ident or has_account:
        return lines
    value, source = ident
    lines = list(lines)
    if value:
        lines.append(("X-HD2-Account: %s" % value).encode("ascii", "ignore"))
    # value 为空（source=uncertain）时**只发 Source**：让自建服跳过 IP/唯一玩家兜底、直接回落公共数据。
    lines.append(("X-HD2-Account-Source: %s" % source).encode("ascii", "ignore"))
    return lines


class Proxy:
    def __init__(self, mod, cert_dir, send_chain=False, spec=None):
        self.mod = mod
        self.spec = spec                      # EngineSpec | None（None = 研究线旧行为）
        self.save = None                      # ActiveSave | None（G2 存档层，main() 里挂）
        self.started_at = time.time()
        self.rewrites = []                    # 最近改写事件（控制面/GUI 读）
        self.cert_dir = Path(cert_dir)
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        leaf = "server.chain.pem" if send_chain else "server.pem"
        self.ctx.load_cert_chain(str(self.cert_dir / leaf), str(self.cert_dir / "server.key"))
        self.ctx.options |= ssl.OP_NO_TICKET
        self.ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        self.ctx.set_servername_callback(self.on_sni)
        # 用于拒绝非白名单 SNI：一个没装证书的上下文，握手会自然失败（不发 alert 之外的任何东西）
        self.empty_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.stats = {"tls": 0, "req": 0, "deny": 0, "rewrite": 0,
                      # 上游连接复用计数：up_new=新建、up_reuse=复用。
                      # 这两个数一眼就能回答「keep-alive 到底有没有生效」。
                      "up_new": 0, "up_reuse": 0}
        # 上游空闲连接池（engine/upconn.py）。None 表示本实例不复用——
        # 但默认开着：2026-12-13 实测每请求建连 0.84 s vs 复用 0.27 s。
        self._up_pool = upconn.Pool()
        # v0.10.1-alpha.5：战团条目缓存的「上次报过的条数」（避免每个 SeasonPass 请求都刷日志）
        self._warbond_seen = 0
        # 运行时 items 目录落盘的 sha256（同内容不重复落；引擎重启后重新落一份）
        self._items_catalog_sha = ""
        # DSH-WRITE-CUSTOMIZE-V1：GET 里看到的每把武器的完整改装记录（写回时补全用）
        self.customize_cache = {}
        # DSH-REPLAY-CUSTOMIZE-V1：最近一次客户端 Customize PUT 的**完整请求**（仅内存）。
        # 里面含会话 token 的 header 字节：**绝不落盘、绝不进日志**，只在显式 replay 时使用。
        self.last_customize_put = None
        # 只放行本机来源（回环 + 本机各网卡 IP）。算一次就够，别每条连接都解析一遍。
        self.local_ips = {"127.0.0.1", self.mod.listen_ip}
        try:
            for addrinfo in socket.getaddrinfo(socket.gethostname(), None):
                self.local_ips.add(addrinfo[4][0])
        except Exception:
            pass

    # ---- M1：spec 取用与控制面事件 -------------------------------------------
    def _spec_part(self, name):
        return getattr(self.spec, name, None) if self.spec is not None else None

    def _capture_spec(self):
        return self._spec_part("capture")

    def _status_spec(self):
        return self._spec_part("status_extra")

    def _warinfo_spec(self):
        return self._spec_part("warinfo")

    def _inventory_spec(self):
        return self._spec_part("inventory")

    def _items_spec(self):
        return self._spec_part("items")

    def _customize_spec(self):
        return self._spec_part("customize")

    def _dump_customize_body(self, body, hits):
        """把改写后的改装响应体落盘（审计：这是客户端**实际会收到**的字节）。"""
        try:
            d = paths.CUSTOMIZE_DUMP_DIR
            d.mkdir(parents=True, exist_ok=True)
            raw = body if isinstance(body, (bytes, bytearray)) else bytes(body)
            if raw[:2] == bytes((0x1F, 0x8B)):
                raw = httpio.maybe_gunzip(raw, {})[0]
            stamp = time.strftime("%Y%m%dT%H%M%S")
            fp = d / ("customize_%s_+%d.json" % (stamp, hits))
            fp.write_bytes(raw)
            log("CUSTOMIZE 已发出响应体落盘 → %s（%d B）" % (fp, len(raw)), audit=True)
        except Exception as e:                    # noqa: BLE001 - 落盘失败不该断请求
            log("⚠ CUSTOMIZE 响应体落盘失败（继续发送）：%r" % e)

    REPLAY_MAX_BODY = 256 * 1024

    def _remember_customize_put(self, method, path, head, body):
        """记住最近一次 Customize PUT 的完整请求 —— **只放内存，绝不写盘**。

        存的是客户端**原始** head（含签名头）与 body；重放时整段 head 重发。
        token 只存在于这里的 bytes 里，不进日志、不进文件、控制面响应也不回显。
        """
        try:
            raw_head = head if isinstance(head, (bytes, bytearray)) else bytes(head)
            raw_body = body if isinstance(body, (bytes, bytearray)) else bytes(body)
            if len(raw_body) > self.REPLAY_MAX_BODY:
                return
            self.last_customize_put = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "method": method, "path": path,
                "head_lines": raw_head.split(b"\r\n"),
                "body": raw_body,
                "body_sha8": hashlib.sha256(raw_body).hexdigest()[:8],
            }
        except Exception as e:            # noqa: BLE001 - 记录失败不影响转发
            log("REPLAY 记录失败（忽略）：%r" % e)

    def _replay_summary(self):
        """只给"有没有、多大、多少个头"——**不回显任何 header 值**。"""
        rec = self.last_customize_put
        if not rec:
            return {"available": False}
        names = []
        for line in rec["head_lines"][1:]:
            if b":" in line:
                names.append(line.split(b":", 1)[0].decode("latin-1", "replace"))
        return {"available": True, "ts": rec["ts"], "method": rec["method"],
                "path": rec["path"], "body_bytes": len(rec["body"]),
                "body_sha8": rec["body_sha8"], "header_names": names}

    def _dump_items_catalog(self, raw, plain):
        """把运行时 /api/Progression/items 目录落盘：原始字节 + 解析后的 JSON 各一份。

        只读旁路：不参与改写、不影响转发内容；失败只记日志。
        按 sha256 去重 —— 同一份目录被轮询多次只落一次（内容变了才再落）。
        用途：离线目录是旧 build 快照（3020 行、不含新武器），
        判定"可改装开关"/做逐字段 diff 只能用这份运行时目录。
        """
        try:
            body = plain if isinstance(plain, (bytes, bytearray)) else bytes(plain)
            sha = hashlib.sha256(body).hexdigest()
            if sha == self._items_catalog_sha:
                return
            doc = json.loads(body)
            n = len(doc) if isinstance(doc, list) else -1
            d = paths.ITEMS_CATALOG_DIR
            d.mkdir(parents=True, exist_ok=True)
            stem = "items_%s_%s" % (time.strftime("%Y%m%dT%H%M%S"), sha[:8])
            p_raw = d / (stem + ".raw")
            p_raw.write_bytes(raw if isinstance(raw, (bytes, bytearray)) else bytes(raw))
            p_json = d / (stem + ".json")
            p_json.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
            self._items_catalog_sha = sha
            log("ITEMS 运行时目录已落盘 → %s（%d 行，sha=%s）" % (p_json, n, sha[:8]), audit=True)
        except Exception as e:                # noqa: BLE001 - 落盘失败不该断请求
            log("⚠ ITEMS 目录落盘失败（继续转发）：%r" % e)

    def _customize_put_backup(self, orig_body, info):
        """写前备份：该武器的完整原始记录 + 当时用的缓存快照（JSONL，可据此还原）。

        写的是**别人的存档**，所以必须留下"写之前是什么"。
        """
        try:
            p = paths.CUSTOMIZE_PUT_BACKUP
            p.parent.mkdir(parents=True, exist_ok=True)
            row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                   "mixId": info.get("mixId"), "slot": info.get("slot"),
                   "from": info.get("from"), "to": info.get("to"),
                   "cache_src": info.get("cache_src"), "cache_ts": info.get("cache_ts"),
                   "before": info.get("before"), "after": info.get("after"),
                   "slots_before": customize_put_hook.slots_of_record(info.get("before")),
                   "slots_after": customize_put_hook.slots_of_record(info.get("after")),
                   "slots_before_hex": customize_put_hook.fmt_slots(
                       customize_put_hook.slots_of_record(info.get("before"))),
                   "request_before": _safe_json(orig_body)}
            with p.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + chr(10))
            log("CUSTOMIZE PUT 备份 → %s" % p, audit=True)
        except Exception as e:                    # noqa: BLE001 - 备份失败不该断请求
            log("⚠ CUSTOMIZE PUT 备份写入失败（继续发送改写后的请求）：%r" % e)

    def _customize_put_spec(self) -> dict:
        """请求侧改写规格：profile 优先；无 spec（legacy 模式）时退回 runtime/customize_put_inject.json。"""
        part = self._spec_part("customize_put")
        if isinstance(part, dict):
            return part
        try:
            cfg = json.loads(paths.CUSTOMIZE_PUT_STATE.read_text(encoding="utf-8"))
            return cfg if isinstance(cfg, dict) else {}
        except Exception:                 # noqa: BLE001 - 没有该文件就是未启用
            return {}

    def _unlock_all_cfg(self) -> dict:
        """「一键解锁全部物品」的规格（未开启返回空 dict）。"""
        cfg = self._inventory_spec()
        ua = (cfg or {}).get("unlockAll") if isinstance(cfg, dict) else None
        if isinstance(ua, dict):
            return ua if ua.get("enabled") else {}
        return {"enabled": True} if ua else {}

    def _unlock_all_enabled(self) -> bool:
        """「一键解锁全部物品」是否开启（v0.10.1-alpha.2：请求期按运行时目录展开）。"""
        return bool(self._unlock_all_cfg().get("enabled"))

    def _note(self, kind, detail):
        """记一条改写事件（控制面/GUI 实时展示；只保留最近 200 条）。"""
        try:
            self.rewrites.append({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "kind": kind,
                                  "detail": str(detail)[:400]})
            if len(self.rewrites) > 200:
                del self.rewrites[:-200]
        except Exception:
            pass

    def _save_observe(self, path, body, hdrs, reqbody=None):
        """G2/G3 存档层：从**上游原始响应**里记身份、目录与结算奖励（不改写，失败只记日志）。

        为什么用原始 body：``items`` 的 catalog_build 必须取**注入前**响应，否则会随
        profile 配置漂移、失去跨版本可比性（研究线 2026-11-23 口径）。
        """
        save = self.save
        if save is None:
            return
        if paths.GETMOTD_MARK in path or paths.GETMESSAGES_MARK in path:
            plain, _ = httpio.maybe_gunzip(body, hdrs)
            try:
                doc = json.loads(plain)
            except (ValueError, TypeError):
                return
            account = doc.get("accountId") if isinstance(doc, dict) else None
            if not account:
                return
            if paths.GETMOTD_MARK in path:
                save.on_getmotd(account)      # SteamID64（主键）
            else:
                save.on_getmessages(account)  # HD2 20 位 id（只作别名）
        elif paths.ITEMS_PATH in path:
            plain, _ = httpio.maybe_gunzip(body, hdrs)
            save.record_items(plain)
        elif paths.MISSION_END_MARK in path:
            # G3：结算响应 = 本局奖励增量（经验/物品/包进度）→ 累加进 earned
            plain, _ = httpio.maybe_gunzip(body, hdrs)
            save.record_mission_end(plain)
        elif stats_hook.is_stats_path(path):
            # G4：终身统计（单调计数器）→ 记录进 earned.stats.profile
            plain, _ = httpio.maybe_gunzip(body, hdrs)
            save.record_stats(plain)
        else:
            kind = purchase_hook.kind_of(path)
            if kind:
                # G5+：购买/解锁响应 → 扣钱 + 授予（负=扣、正=授予；10s 窗口去重）
                plain, _ = httpio.maybe_gunzip(body, hdrs)
                save.record_purchase(plain, kind, request_body=reqbody)

    # ---- 上游连接（keep-alive）：见 engine/upconn.py 里的实测依据 ------------------
    def _upstream_key(self):
        """池化 key。**故意不含解析出来的 IP**：GSLB 每 30–90 s 换答案，
        但已建立的连接连着哪个后端都一样能用（2026-12-13 实测四个后端同速）。
        带上 IP 会让复用永远落空。也用不到端口解析，所以**不触发 DoH**。
        """
        return (self.mod.host, self.mod.upstream_test or "", self.mod.socks or "")

    def _upstream_target(self):
        """(ip, port)。**只在需要新建连接时调用** —— 复用连接时连 DoH 都不必做。

        这一点在坏时段尤其值钱：`upstream_addr` 每次要往 DoH 服务发一个 HTTPS 请求，
        而它在「复用连接」的路径上完全用不着。
        """
        return upstream.upstream_addr(self.mod, self.mod.host)

    def _open_upstream(self):
        """新建一条上游连接（TCP [+SOCKS 中转] [+TLS]）。"""
        ip, port = self._upstream_target()
        # 运输层可换（relay.py）：实测直连该端点 10.5 KB/s、经近端跳板 263 KB/s。
        raw = relay.connect(ip, port, timeout=20, spec=self.mod.socks)
        if self.mod.upstream_test:
            return raw                      # 测试上游是明文 HTTP，不做 TLS
        ctx = getattr(self, "_up_ctx", None)
        if ctx is None:
            # 每个请求都 create_default_context() 会把 CA 库重读一遍，没必要。
            ctx = ssl.create_default_context()
            self._up_ctx = ctx
        return ctx.wrap_socket(raw, server_hostname=self.mod.host)

    def _upstream_exchange(self, payload):
        """在（可能复用的）上游连接上完成一次请求/响应，返回响应的原始字节。

        keep-alive 的标准坑：借来的空闲连接可能已被服务器关掉，第一次收发会失败。
        这时**只在复用连接上换一条新连接重试一次**；新连接再失败就是真失败，
        不能继续重发 —— 否则 PUT/POST 可能被执行两次。
        """
        key = self._upstream_key()
        up = self._up_pool.take(key)
        reused = up is not None
        if reused:
            self.stats["up_reuse"] += 1
        else:
            up = self._open_upstream()
            self.stats["up_new"] += 1
        while True:
            try:
                up.settimeout(60)
                up.sendall(payload)
                resp, reusable = upconn.read_response(up)
            except Exception:
                upconn.close_quiet(up)
                if reused:
                    reused = False
                    up = self._open_upstream()
                    self.stats["up_new"] += 1
                    continue
                raise
            if reusable:
                self._up_pool.put(key, up)
            else:
                upconn.close_quiet(up)
            return resp

    def on_sni(self, sslsock, servername, ctx):
        # 单域名白名单：别的 SNI 一律拒绝（不是开放代理）
        if servername != self.mod.host:
            self.stats["deny"] += 1
            log_throttled("sni-deny", "SNI DENY %r (allowlist=%s)" % (servername, self.mod.host))
            return self.empty_ctx
        return None

    def handle(self, conn, addr):
        # 先按来源过滤、再谈 TLS：局域网里的其它设备和扫描器连握手机会都不给，
        # 也不会拿到我们的证书（1.04 之前是先握手、拿到证书之后才 PEER DENY）。
        if addr[0] not in self.local_ips:
            self.stats["deny"] += 1
            log_throttled("peer-deny",
                          "PEER DENY %s:%d (only local connections allowed)" % (addr[0], addr[1]))
            try:
                conn.close()
            except Exception:
                pass
            return
        try:
            conn.settimeout(30)
            tls = self.ctx.wrap_socket(conn, server_side=True)
        except Exception as e:
            self.stats["deny"] += 1
            # 客户端在握手阶段断开，绝大多数是「不信任本机 CA」（其余是扫描器/探测）：
            # 这种失败在客户端只会显示通用网络错误，所以日志必须给出可操作提示。
            hint = ""
            if isinstance(e, ssl.SSLError) or "SSL" in type(e).__name__:
                hint = ("（多为客户端不信任本机 CA：点 GUI「安装 / 修复」或运行 "
                        "hd2proxy.exe install 重新导入信任）")
            log_throttled("tls-reject",
                          "TLS REJECTED %s:%d %r%s" % (addr[0], addr[1], e, hint))
            try:
                conn.close()
            except Exception:
                pass
            return
        self.stats["tls"] += 1
        try:
            tls.settimeout(60)
            while True:
                head, rest = httpio.read_head(tls)
                if not head:
                    break
                first, hdrs = httpio.parse_headers(head)
                body = rest
                if "chunked" in hdrs.get("transfer-encoding", "").lower():
                    body = httpio.dechunk(body)
                else:
                    need = int(hdrs.get("content-length", "0") or 0)
                    while len(body) < need:
                        c = tls.recv(65536)
                        if not c:
                            break
                        body += c
                self.stats["req"] += 1
                path = first.split(" ")[1] if len(first.split(" ")) > 1 else ""
                # 必要日志里只留“改写/错误”；逐条 REQ/RESP 只在 --verbose 时写。
                if logutil.VERBOSE:
                    log("REQ %s %s %dB" % (first.split(" ")[0], path[:80], len(body)))
                capture.capture_request(
                    path, body, hdrs,
                    method=first.split(" ")[0] if " " in first else "",
                    spec=self._capture_spec())
                # 签名研究专用的头部落盘（默认关闭，见 hooks/capture.capture_request_head）
                capture.capture_request_head(
                    path, head, body,
                    method=first.split(" ")[0] if " " in first else "",
                    spec=self._capture_spec())
                # DSH-REPLAY-CUSTOMIZE-V1：Customize PUT 的①头指纹（只进日志、不含原值）
                # ②完整请求（含签名头的 head + body）只进内存，供显式重放。
                _rq_method = first.split(" ")[0] if " " in first else ""
                if _rq_method == "PUT" and customize_put_hook.is_path(path):
                    log("CUSTOMIZE PUT headers: %s" % _header_fingerprint(hdrs))
                    self._remember_customize_put(_rq_method, path, head, body)
                # G2：登录**请求体**里的 clientVersion（catalog_build 的第三段，不是必需字段）
                if self.save is not None and body and paths.LOGIN_PATH in path:
                    try:
                        self.save.note_login(body)
                    except Exception as e:        # noqa: BLE001
                        log("clientVersion 记录失败：%r" % e)
                # G5：局内消耗（请求体）→ inventory_amounts 扣减（下限 0、保留行）
                if (self.save is not None and not self.mod.passthrough and body
                        and consume_hook.is_path(path)):
                    try:
                        self.save.record_consume(body)
                    except Exception as e:        # noqa: BLE001
                        log("消耗扣减记录失败：%r" % e)
                # G5：成就上报（请求体）→ earned.achievements（per-key max）
                if (self.save is not None and not self.mod.passthrough and body
                        and achievements_hook.is_path(path)):
                    try:
                        self.save.record_achievements(body)
                    except Exception as e:        # noqa: BLE001
                        log("成就上报记录失败：%r" % e)
                # DSH-WRITE-CUSTOMIZE-V1：请求侧改写（把值写进**服务端记录**，重启后仍在）
                # 三道闸都在 hooks/customize_put 里：缓存完整性 / 无缓存不改写 / 非目标槽断言。
                _put_orig = body
                _put_info = None
                _method = first.split(" ")[0] if " " in first else ""
                if (not self.mod.passthrough and body and _method == "PUT"
                        and customize_put_hook.is_path(path)):
                    _cp_spec = self._customize_put_spec()
                    _cp_reason = "off"
                    _new_body = None
                    if _cp_spec.get("enabled"):
                        try:                      # 闸 1：客户端自报的最新状态也进缓存
                            customize_put_hook.remember_from_put(
                                self.customize_cache,
                                json.loads(bytes(body).decode("utf-8", "replace")))
                        except Exception:         # noqa: BLE001
                            pass
                        _new_body, _put_info, _cp_reason = customize_put_hook.apply(
                            body, _cp_spec, self.customize_cache)
                    if _new_body is not None:
                        body = _new_body
                        self._customize_put_backup(_put_orig, _put_info)
                        # 日志必须打**完整 8 槽**（十六进制 + 十进制）：一旦下标错位，
                        # 看日志第一眼就能发现，而不是等面板数字不对再猜。下标一律 0-based。
                        _chg = _put_info.get("changes") or [{"slot": _put_info["slot"],
                                                             "from": _put_info["from"],
                                                             "to": _put_info["to"]}]
                        log("CUSTOMIZE PUT mixId=%d %s（全量记录改写后转发）"
                            % (_put_info["mixId"],
                               ", ".join("槽%d(0-based) %s → %s" % (c["slot"], c["from"], c["to"])
                                         for c in _chg)), audit=True)
                        log("  前: %s" % customize_put_hook.fmt_slots(
                            customize_put_hook.slots_of_record(_put_info.get("before"))), audit=True)
                        log("  后: %s" % customize_put_hook.fmt_slots(
                            customize_put_hook.slots_of_record(_put_info.get("after"))), audit=True)
                        self._note("CUSTOMIZE PUT", "mixId=%d slot%d %s→%s"
                                   % (_put_info["mixId"], _put_info["slot"],
                                      _put_info["from"], _put_info["to"]))
                        self.stats["rewrite"] += 1
                    elif _cp_reason in ("no-cache", "assert"):
                        # 唯一可能「静默改坏其它槽」的两条路径：必须留痕
                        log("CUSTOMIZE PUT skip: %s for mixId=%s（放行原始请求）"
                            % (_cp_reason,
                               (customize_put_hook.mix_of(_safe_json(_put_orig)) or "?")),
                            audit=True)
                lines = [head.split(b"\r\n")[0]]
                _conditional = (b"if-none-match:", b"if-modified-since:", b"if-match:",
                                b"if-unmodified-since:", b"if-range:")
                _stripped = False
                _has_account = False
                for line in head.split(b"\r\n")[1:]:
                    low = line.lower()
                    if low.startswith(b"connection:"):
                        continue
                    if low.startswith(b"x-hd2-account:"):
                        _has_account = True       # 客户端 lobby 请求自带：保留，不重复加
                    # 1.15：Status 是我们要改写的那一个响应。如果客户端带条件请求头
                    # （If-None-Match / If-Modified-Since 等），上游会回 304 且**没有响应体** ——
                    # 我们就没东西可改，客户端继续用自己缓存的旧战况（现场表现：游戏在走代理、
                    # player planet 一行行地出，却一条 REWRITE 都没有）。
                    # 所以对这一个路径剥掉条件头，让上游总是回 200 + 完整 body。
                    if paths.ALLOWED_PATH in path and low.startswith(_conditional):
                        _stripped = True
                        continue
                    lines.append(line)
                if _stripped:
                    log_throttled("status-conditional",
                                  "Status 条件请求头已剥离（否则上游 304 无响应体，就没法改写）",
                                  every=3600)
                # v0.7.0：自建服身份分档 —— 给上游补 X-HD2-Account（+ 来源标注）。
                # 客户端登录体里没有账号 id、首屏读档也早于身份出现，所以这一层必须由引擎盖章；
                # 身份未校验时用 _last 预绑定值并标 source=prebind，服务端可自行决定信不信。
                _ident = self.save.identity_header() if self.save is not None else None
                lines = stamp_identity_header(lines, _ident, _has_account)
                if _put_info is not None:
                    _fixed, _ok = _fix_req_headers(lines, len(body))
                    if _ok:
                        lines = _fixed
                    else:
                        # 分块请求：手里的 body 是 dechunk 过的，放弃改写（fail-open）
                        log_throttled("customize-put-te",
                                      "CUSTOMIZE PUT 带 Transfer-Encoding → 本次不改写（fail-open）",
                                      every=60)
                        body = _put_orig
                        _put_info = None
                # 请求侧要**保持连接**（复用的前提）；响应侧能不能复用由 upconn 成帧后判断。
                lines.append(b"Connection: keep-alive")
                try:
                    resp = self._upstream_exchange(
                        b"\r\n".join(lines) + b"\r\n\r\n" + body)
                except Exception as e:
                    log("upstream error %r" % e)
                    break
                rhead, _, rbody = resp.partition(b"\r\n\r\n")
                rfirst, rhdrs = httpio.parse_headers(rhead)
                # 上游非 2xx 必须留痕。2026-12-11 事故：客户端报 HTTP 422，而引擎侧
                # **一行证据都没有** —— 因为非 verbose 下只有 /Status 端点会打 STATUS 行，
                # consume / Customize PUT / inventory 这些端点的 4xx/5xx 完全静默。
                # 只记「方法 + 路径 + 状态码 + 大小」，**不记 body**（可能含账号数据）；
                # 同一个 (状态码, 路径) 60 秒内只报一次，避免刷屏。
                try:
                    _parts = rfirst.split(" ")
                    _up_status = int(_parts[1]) if len(_parts) >= 2 else 0
                except (TypeError, ValueError):
                    _up_status = 0
                if _up_status >= 300:
                    _clean_path = str(path or "").split("?", 1)[0]
                    log_throttled("upstream-%d-%s" % (_up_status, _clean_path),
                                  "UPSTREAM %s %s -> %d (%dB)"
                                  % (_method or "?", _clean_path, _up_status, len(rbody)),
                                  every=60)
                client_close = "close" in (hdrs.get("connection", "") or "").lower()
                dechunked = False
                if "chunked" in rhdrs.get("transfer-encoding", "").lower():
                    rbody = httpio.dechunk(rbody)
                    dechunked = True
                capture.capture_response(path, rbody, rhdrs, spec=self._capture_spec())
                # 新 build 内容侦察（只读旁路，拿的是改写前的原始响应）：
                # 物品目录变化 / 星球效果(planetActiveEffects) 变化都从这里落基线。
                content_watch.observe_response(path, rbody, rhdrs)
                if logutil.VERBOSE:
                    log("RESP %s %dB"
                        % (rfirst.split(" ")[1] if " " in rfirst else rfirst, len(rbody)))
                elif paths.ALLOWED_PATH in path:
                    # 非 verbose 也留一行 Status 回执：这是“游戏有没有来拉战况”的唯一证据。
                    # 排查时它能把“没来拉”和“拉了但没改写”分开（两种现场都遇到过）。
                    log("STATUS %s %dB" % (rfirst.split(" ")[1] if " " in rfirst else "?", len(rbody)))
                if paths.ALLOWED_PATH in path and " 304 " in (" " + rfirst + " "):
                    log_throttled("status-304",
                                  "WARN: Status 返回 304 且没有响应体 —— 这次无法改写（条件头已剥离，下次应恢复）",
                                  every=300)

                # 跟踪玩家触碰过的星球：lobby 的 planetId，以及 Operation/Mission 的 planetIndex
                if body and any(k in path for k in ("/api/lobby", "/api/Operation",
                                                    "/api/Account/ReportPosition")):
                    try:
                        m = re.search(rb'"planetIndex"\s*:\s*(-?\d+)', body)
                        why = "mission"
                        if not m:
                            m = re.search(rb'"planetId"\s*:\s*(-?\d+)', body)
                            why = "lobby"
                        if m:
                            pi = int(m.group(1))
                            if pi >= 0:
                                self.mod.note_planet(pi, why)
                    except Exception:
                        pass

                out_body = rbody
                rewrite_added = 0
                dropped_encoding = False
                # DSH-WARINFO-SETTINGS-V1：生态借用的实际落点
                if (not self.mod.passthrough) and paths.WARINFO_MARK in path and rbody:
                    plain, was_gz = httpio.maybe_gunzip(rbody, rhdrs)
                    try:
                        wi_body, wi_n = warinfo.apply(plain, spec=self._warinfo_spec())
                    except Exception as e:
                        log("warinfo rewrite skipped: %r" % e)
                        wi_body, wi_n = plain, 0
                    if wi_n:
                        self.stats["rewrite"] = self.stats.get("rewrite", 0) + 1
                        out_body = wi_body
                        dropped_encoding = was_gz
                        log("REWRITE-WARINFO %d planet(s) settingsHash 已改%s"
                            % (wi_n, " [from gzip]" if was_gz else ""), audit=True)
                        self._note("warinfo", "%d planet(s)" % wi_n)
                if (not self.mod.passthrough) and paths.ALLOWED_PATH in path and rbody:
                    plain, was_gz = httpio.maybe_gunzip(rbody, rhdrs)
                    plan = {}
                    try:
                        candidate_plan = (self.spec.status_plan
                                          if self.spec is not None
                                          and self.spec.status_plan is not None
                                          else self.mod.effective_plan())
                        status_doc = json.loads(plain)
                        plan, filtered = resolve_plan(status_doc, candidate_plan)
                        if filtered:
                            detail = ", ".join(
                                "planet %d %s(%s) != owner(%s)" %
                                (p, name, faction, owner or "unknown")
                                for p, name, faction, owner in filtered)
                            log("FACTION FILTER: " + detail)
                        new_body, rewrite_added = rewrite_status(plain, plan, self._status_spec())
                    except Exception as e:
                        log("rewrite skipped: %r" % e)
                        new_body, rewrite_added = plain, 0
                    if rewrite_added:
                        self.stats["rewrite"] += 1
                        out_body = new_body
                        dropped_encoding = was_gz
                        summary = ", ".join("planet %d -> %s" % (p, ids)
                                            for p, ids in sorted(plan.items())) or "extra: campaigns/owner"
                        active = self.mod.active_names()
                        trials = self.mod.active_stratagem_names()
                        label = "+".join(active) if active else "(none)"
                        trial_label = "、".join(x["name"] for x in trials) or "(none)"
                        log("REWRITE +%d entries (%s) 变种=%s 战备试用=%s%s"
                            % (rewrite_added, summary, label, trial_label,
                               " [from gzip]" if was_gz else ""), audit=True)
                        self._write_status(plan, label, trials)
                        self._note("status", "+%d entries %s" % (rewrite_added, summary))
                    else:
                        # 200 有响应体但没加任何条目：最常见是"游戏在报告星球之前就拉了 Status"，
                        # 属于正常时序（下一发就会改）；也可能是没选变种。措辞按这两种情况写。
                        _pl = {str(k): v for k, v in plan.items()}
                        if not _pl:
                            log_throttled("status-noplan",
                                          "Status 200 但还没有可注入的星球 —— 游戏报告星球位置后会改写"
                                          "（如果一直不生效：重启一次游戏，或在星图里等 Status 刷新）",
                                          every=300)
                        else:
                            log_throttled("status-nochange",
                                          "Status 200 但没有新增条目（plan=%s）—— 这些 id 可能已经在响应里了"
                                          % json.dumps(_pl, ensure_ascii=False), every=300)

                elif (not self.mod.passthrough) and paths.INV_PATH in path and rbody:
                    # DSH_GWE_INV_V1：拥有的物品清单注入/移除（见 _gwe_inventory_rewrite）
                    plain, was_gz = httpio.maybe_gunzip(rbody, rhdrs)
                    try:
                        new_body, inv_added, inv_removed = inventory.inventory_rewrite(
                            plain, spec=self._inventory_spec())
                    except Exception as e:
                        log("inventory rewrite failed: %r" % e)
                        new_body, inv_added, inv_removed = None, 0, 0
                    if new_body is not None and (inv_added or inv_removed):
                        out_body = new_body
                        rewrite_added = inv_added + inv_removed
                        dropped_encoding = was_gz
                        self.stats["rewrite"] += 1
                        log("INV REWRITE +%d -%d 行%s"
                            % (inv_added, inv_removed, " [from gzip]" if was_gz else ""),
                            audit=True)
                        self._note("inventory", "+%d -%d 行" % (inv_added, inv_removed))

                elif (not self.mod.passthrough) and paths.ITEMS_PATH in path and rbody:
                    # DSH_GWE_ITEMS_V1：往服务端物品目录里补一条（克隆同族记录，改 itemId/mixId）
                    plain, was_gz = httpio.maybe_gunzip(rbody, rhdrs)
                    # 只读旁路：运行时目录落盘（离线目录已过期，判定只能用这份）
                    self._dump_items_catalog(rbody, plain)
                    # 一键解锁：缓存**运行时客户端目录**（离线目录是子集，不能用于"解锁全部"）
                    if self._unlock_all_enabled():
                        try:
                            _cat = json.loads(plain)
                            if isinstance(_cat, list):
                                n = unlock_all.set_catalog(_cat)
                                log("UNLOCK 运行期目录已缓存 %d 行" % n)
                        except Exception as e:      # noqa: BLE001 - 目录解析失败不影响代理
                            log("UNLOCK 目录解析失败（本次不缓存）: %r" % e)
                    try:
                        new_body, items_added = items.items_rewrite(plain, spec=self._items_spec())
                    except Exception as e:
                        log("items rewrite failed: %r" % e)
                        new_body, items_added = None, 0
                    if new_body is not None and items_added:
                        out_body = new_body
                        rewrite_added = items_added
                        dropped_encoding = was_gz
                        self.stats["rewrite"] += 1
                        log("ITEMS REWRITE +%d entries%s"
                            % (items_added, " [from gzip]" if was_gz else ""), audit=True)
                        self._note("items", "+%d entries" % items_added)

                elif (not self.mod.passthrough) and paths.SEASONPASS_PATH in path and rbody \
                        and paths.SEASONPASS_BUY_PATH not in path:
                    # v0.10.1-alpha.5：缓存战团条目表（26 个战团的 itemIds 并集）—— 军械库解锁态看这份名单。
                    # 客户端 +16 s 先拉 /api/Progression、+19 s 才拉 /api/SeasonPass ⇒ 本次只学到、落盘，
                    # 下一次会话起生效（内置兜底 data/catalogs/warbond_items.json 让首跑就有效）。
                    if self._unlock_all_enabled():
                        try:
                            plain, _was_gz = httpio.maybe_gunzip(rbody, rhdrs)
                            n = unlock_all.set_seasonpass(json.loads(plain))
                            if n and self._warbond_seen != n:
                                self._warbond_seen = n
                                log("UNLOCK 战团条目已缓存 %d 条（全部按「已领取」下发）" % n)
                        except Exception as e:      # noqa: BLE001 - 缓存失败不影响代理
                            log("UNLOCK 战团列表解析失败（本次不缓存）: %r" % e)

                elif (not self.mod.passthrough) and paths.CUSTOMIZE_PATH in path and rbody:
                    # DSH-GWE-CUSTOMIZE-V1：L2 改装槽快照改写（见 _gwe_customize_rewrite）
                    # v0.10.1-alpha.4：一键解锁时给所有可改装武器补空槽条目（空白号该响应是空数组）
                    plain, was_gz = httpio.maybe_gunzip(rbody, rhdrs)
                    # DSH-WRITE-CUSTOMIZE-V1：把这把武器的**服务端真实记录**记进缓存 ——
                    # 后面改请求侧 PUT 时要「全量重写」，靠它补全 modes-only PUT 缺的 customizations。
                    try:
                        _doc = json.loads(plain.decode("utf-8", "replace")
                                          if isinstance(plain, (bytes, bytearray)) else plain)
                        customize_put_hook.remember(self.customize_cache, _doc)
                    except Exception:                     # noqa: BLE001 - 缓存失败不影响改写
                        pass
                    try:
                        new_body, cz_hits = inventory.customize_rewrite(
                            plain, spec=self._customize_spec(),
                            unlock_all_enabled=self._unlock_all_enabled())
                    except Exception as e:
                        log("customize rewrite failed: %r" % e)
                        new_body, cz_hits = None, 0
                    if new_body is not None and cz_hits:
                        out_body = new_body
                        rewrite_added = cz_hits
                        dropped_encoding = was_gz
                        self.stats["rewrite"] += 1
                        log("CUSTOMIZE REWRITE +%d entry/slot(s)%s"
                            % (cz_hits, " [from gzip]" if was_gz else ""), audit=True)
                        self._note("customize", "+%d entry/slot(s)" % cz_hits)
                        # 把**实际发给客户端的 body**落盘：日志只说"我改了"，
                        # 但"客户端到底收到了什么"必须以文件为证（2026-12-02 教训：
                        # 请求侧那次日志说改了、服务端却拒了）。
                        self._dump_customize_body(new_body, cz_hits)

                # G2 存档层：身份/目录记录 + Progression 根响应合并
                # 与上面的「配置驱动改写链」正交：只认精确根路径 `/api/Progression`，
                # 身份与目录取**上游原始响应**（items 必须注入前，否则 catalog_build 漂移）。
                _ua_on = self._unlock_all_enabled()
                if (self.save is not None or _ua_on) and not self.mod.passthrough and rbody:
                    try:
                        if self.save is not None:
                            self._save_observe(path, rbody, rhdrs, reqbody=body)
                        if progression.is_root_path(path):
                            plain, was_gz = httpio.maybe_gunzip(rbody, rhdrs)
                            _ua_cfg = self._unlock_all_cfg() if _ua_on else {}
                            new_body, save_n = progression.apply(
                                plain, self.save, unlock_all_enabled=_ua_on,
                                forge_flags=int(_ua_cfg.get("flags") or 0),
                                forge_xp=int(_ua_cfg.get("xp") or 0))
                            if save_n:
                                out_body = new_body
                                rewrite_added = save_n
                                dropped_encoding = was_gz
                                self.stats["rewrite"] += 1
                                log("SAVE REWRITE +%d field(s)（存档 %s）%s"
                                    % (save_n, self.save.save_id,
                                       " [from gzip]" if was_gz else ""), audit=True)
                                self._note("save", "+%d field(s)" % save_n)
                        elif stats_hook.is_stats_path(path):
                            # G4：终身统计逐 key 取 max（只抬不降；新号返回 0 也不抹掉本地战绩）
                            plain, was_gz = httpio.maybe_gunzip(rbody, rhdrs)
                            new_body, stats_n = stats_hook.apply(plain, self.save)
                            if stats_n:
                                out_body = new_body
                                rewrite_added = stats_n
                                dropped_encoding = was_gz
                                self.stats["rewrite"] += 1
                                log("SAVE STATS +%d field(s)（存档 %s）%s"
                                    % (stats_n, self.save.save_id,
                                       " [from gzip]" if was_gz else ""), audit=True)
                                self._note("save-stats", "+%d field(s)" % stats_n)
                        elif paths.INV_PATH in path:
                            # G5：库存数量只抬不降 —— 上游给得少（离线/私服/回滚）时用本机账本兜底。
                            # 若上面的配置注入已经改过 body，就在**注入后的视图**上合并，避免互相覆盖。
                            _src = out_body if rewrite_added else rbody
                            plain, was_gz = httpio.maybe_gunzip(_src, rhdrs)
                            new_body, inv_n = self.save.apply_inventory(plain)
                            if inv_n:
                                out_body = new_body
                                rewrite_added += inv_n
                                if _src is rbody:
                                    dropped_encoding = was_gz
                                self.stats["rewrite"] += 1
                                log("SAVE INV +%d 行（存档 %s，只抬不降）%s"
                                    % (inv_n, self.save.save_id,
                                       " [from gzip]" if was_gz else ""), audit=True)
                                self._note("save-inv", "+%d rows" % inv_n)
                    except Exception as e:    # noqa: BLE001 - 存档层异常绝不打断游戏
                        log("存档层处理失败（本次跳过）：%r" % e)

                # 只要动过 body（去 chunk / 解 gzip / 改写）就必须重写响应头，
                # 否则客户端仍按 chunked 或旧长度解析 → 直接失败
                # （curl 表现为 HTTP 200 + 0 字节 + exit 56）。
                if dechunked or rewrite_added:
                    rhead = self._fix_headers(rhead, len(out_body),
                                              keep_encoding=not dropped_encoding)

                tls.sendall(rhead + b"\r\n\r\n" + out_body)
                if client_close:
                    break
        except Exception as e:
            log("handler error: %r" % e)
        finally:
            try:
                tls.close()
            except Exception:
                pass

    @staticmethod
    def _write_status(plan, active, stratagems=None):
        """给面板看的运行时状态（原子写）。"""
        try:
            paths.RUNTIME.mkdir(parents=True, exist_ok=True)
            doc = {
                "planet": next(iter(plan), None),
                "planets": sorted(plan.keys()),
                "plan": {str(k): v for k, v in plan.items()},
                "variant": active,
                "stratagems": stratagems or [],
                "rewritten_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "pid": os.getpid(),
            }
            tmp = paths.STATUS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            tmp.replace(paths.STATUS_FILE)
        except Exception as e:
            log("status write failed: %r" % e)

    @staticmethod
    def _fix_headers(rhead, new_len, keep_encoding=True):
        kept = [rhead.split(b"\r\n")[0]]
        for line in rhead.split(b"\r\n")[1:]:
            low = line.lower()
            if low.startswith((b"content-length:", b"transfer-encoding:", b"connection:")):
                continue
            if not keep_encoding and low.startswith(b"content-encoding:"):
                continue
            kept.append(line)
        kept.append(b"Content-Length: %d" % new_len)
        kept.append(b"Connection: close")
        return b"\r\n".join(kept)




def port_owner_report(port):
    """谁在监听这个端口：返回 ["python.exe (PID 1234)", ...]。

    1.16 加它是因为现场日志里只有一行 "端口被占了"，看不出是旧代理还是加速器 ——
    而这两种处理方式完全不同（杀旧进程 / 关加速器）。

    走 ``sysprobe.port_listeners``（一条 ``netstat -ano`` + Toolhelp 快照 + 缓存），
    不再自己 spawn netstat/tasklist：这里以前最多要跑 1+N 个控制台子进程，
    引擎被 GUI 拉起时这些子进程会各自闪一个控制台窗口。
    """
    from . import sysprobe

    owners, seen = [], set()
    try:
        listeners = sysprobe.port_listeners(port)
    except Exception as e:                            # noqa: BLE001 - 诊断失败不能影响退出码
        return ["（查询端口占用失败：%r）" % (e,)]
    for item in listeners:
        pid = int(item.get("pid") or 0)
        if pid <= 0 or pid in seen:
            continue
        seen.add(pid)
        owners.append("%s (PID %d)" % (item.get("name") or "?", pid))
    return owners or ["（netstat 没列出监听者 —— 可能是系统保留/WinNAT/端口代理）"]



# ==== M1：引擎上下文 + 启动入口 ===============================================



def status_warnings(cert, sp, host="", listen_ip="") -> list:
    """把「会让流量/握手悄悄失败」的原因汇成给人看的一句话列表。

    这里只放**用户能采取动作**的项：
      * 证书未受信任 → 点「安装 / 修复」重新导入 CA
      * 系统代理开着且该域名不在绕过列表 → 客户端整体走代理，hosts 被绕过
    """
    warnings = list((cert or {}).get("warnings") or [])
    sp = sp or {}
    if sp.get("enabled") and sp.get("would_bypass_hosts", True):
        warnings.append(
            "检测到系统代理（%s）：**使用系统代理的客户端**会把主机名直接交给代理（CONNECT），"
            "这类客户端不查本地 hosts —— 是否真被绕过取决于该客户端自己的 HTTP 栈"
            "（实测 .NET/WinINET 会绕；HD2 客户端的 API 请求不绕）。"
            "若出现『hosts 在位但引擎 stats.req=0』，再考虑关系统代理、或在代理软件里把 %s "
            "映射到 %s。"
            % (sp.get("server") or "?", host or "目标域名", listen_ip or "本机监听地址"))
    return warnings


def _capture_state(proxy) -> dict:
    """抓包状态快照（控制面 /status 用）：enabled/dir/paths。"""
    cap = {}
    if proxy.spec is not None and isinstance(proxy.spec.capture, dict):
        cap = proxy.spec.capture
    return {"enabled": bool(cap.get("enabled")), "dir": cap.get("dir") or "",
            "paths": list(cap.get("paths") or [])}


class EngineContext:
    """控制面 / GUI 需要的运行期上下文（单实例）。"""

    def __init__(self, proxy, mod, spec, *, cert_dir, host, listen_ip, port, crl_port,
                 profile_path=None, profile_name=None):
        self.proxy = proxy
        self.mod = mod
        self.spec = spec
        self.cert_dir = Path(cert_dir)
        self.host = host
        self.listen_ip = listen_ip
        self.port = port
        self.crl_port = crl_port
        self.profile_path = Path(profile_path) if profile_path else None
        self.profile_name = profile_name
        self.started_at = time.time()
        self.shutdown = threading.Event()
        self.reload_cb = None          # (profile_dict) -> dict  由 main 注入
        self.verify_cb = None          # () -> dict
        self.capture_cb = None         # (bool, dir|None) -> dict
        self.set_passthrough_cb = None  # (bool) -> dict
        self.control = None            # control.ControlServer

    # ---- 状态快照（/status） -------------------------------------------------
    def _cert_with_trust(self) -> dict:
        """证书状态 + **信任库结论**（带缓存，避免 0.6s 轮询里 spawn certutil）。

        2026-12-11 事故：`/status` 一直用 `check_trust=False`，于是「CA 不在根存储」这条
        警告永远进不了 GUI —— 用户看到的是「剩 48 小时」一片正常，实际游戏 TLS 全被拒。
        现在按 60 秒 TTL 真查一次信任库，其余轮询复用上次结果。
        """
        from . import certs as _certs
        now = time.time()
        cached = getattr(self, "_trust_cache", None)
        if cached is None or now - cached[0] > 60.0:
            try:
                info = _certs.cert_status(self.cert_dir, check_trust=True)
            except Exception:                       # noqa: BLE001 - 查失败退化成"没查"
                info = _certs.cert_status(self.cert_dir)
            cached = (now, info)
            self._trust_cache = cached
        return dict(cached[1])

    def status(self) -> dict:
        import hd2proxy
        proxy = self.proxy
        cert = self._cert_with_trust()
        sp = sysprobe.system_proxy(self.host)
        warnings = status_warnings(cert, sp, self.host, self.listen_ip)
        return {
            "version": hd2proxy.__version__,
            "pid": os.getpid(),
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "host": self.host,
            "listen_ip": self.listen_ip,
            "port": self.port,
            "crl_port": self.crl_port,
            "mode": "passthrough" if (proxy.spec.passthrough if proxy.spec is not None
                                      else self.mod.passthrough) else "rewrite",
            "config_mode": "profile" if proxy.spec is not None else "legacy",
            "profile": self.profile_name,
            "profile_path": str(self.profile_path) if self.profile_path else None,
            "control_port": getattr(self.control, "port", None),
            "stats": dict(proxy.stats),
            "cert": cert,
            "system_proxy": sp,
            # 上游运输路线：direct / socks5://host:port / invalid(...)。配了中转看不到它，
            # 等于「以为走了跳板其实没走」——2026-12-12 定因那轮踩过的正是这类信息缺口。
            "route": relay.route_label(self.mod.socks),
            "warnings": warnings,
            "planets": self.mod.target_planets(),
            "capture": _capture_state(proxy),
            "save": (proxy.save.status() if proxy.save is not None else None),
            "rewrites": list(proxy.rewrites)[-50:],
            "log": str(paths.PROXY_LOG),
        }

    def note(self, message):
        log(message)


def _split_addr(value, default):
    """'ip:port' -> (ip, port)；空/invalid -> default。"""
    if not value:
        return default
    try:
        host, _, port = str(value).rpartition(":")
        return host or default[0], int(port)
    except Exception:
        return default


def build_parser():
    ap = argparse.ArgumentParser(description="HD2 本机 MITM 代理引擎（M1）")
    ap.add_argument("--config", default=str(paths.LEGACY_DIR / "config.example.json"),
                    help="旧式 config.json（无 profile 时使用）")
    ap.add_argument("--catalog", default=str(paths.LEGACY_DIR / "variant_catalog.json"))
    ap.add_argument("--cert-dir", default=str(paths.CERT_DIR))
    ap.add_argument("--cert-mode", choices=["leaf", "ca"], default="ca",
                    help="ca = 游戏唯一可用形态（默认）；leaf 仅离线实验")
    ap.add_argument("--passthrough", action="store_true", help="纯转发，不改写")
    ap.add_argument("--port", type=int, default=0, help="覆盖监听端口（默认取配置）")
    ap.add_argument("--listen-ip", default="", help="覆盖监听 IP（默认取配置）")
    ap.add_argument("--profile", default="", help="schema v2 profile 路径（产品模式）")
    ap.add_argument("--control-port", type=int, default=-1,
                    help="-1=按 profile/默认 17897；0=不启控制面")
    ap.add_argument("--no-control", action="store_true", help="不启控制面")
    ap.add_argument("--no-auto-renew", action="store_true", help="关闭启动前自动续证")
    ap.add_argument("--allow-multi", action="store_true",
                    help="跳过单实例闸门（调试用：允许再起一个，且不抢 engine.json）")
    ap.add_argument("--allow-loopback", action="store_true",
                    help="允许回环监听（仅离线测试/自检用；游戏客户端会拒绝回环）")
    ap.add_argument("--verbose", action="store_true", help="逐条 REQ/RESP 日志")
    ap.add_argument("--dev", action="store_true")
    ap.add_argument("--drop-def", default="")
    ap.add_argument("--add-def", default="")
    ap.add_argument("--inject", default="")
    return ap


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    logutil.ensure_utf8_console()          # GBK 控制台打印 ⚠ 会崩进程
    a = build_parser().parse_args(argv)

    # ---- 0. 单实例闸门（缺陷记录见 engine/instancelock.py）-------------------
    # 顺序要紧：必须在**绑定任何端口之前**。第二个实例只要监听地址或控制面端口跟第一个不同，
    # 就能起来，然后写 engine.json 把正在跑的那个实例的随机 token 顶掉 ⇒ GUI/CLI 全 401。
    _inst_lock = None
    if not a.allow_multi:
        from . import instancelock as _inst
        try:
            _inst_lock = _inst.acquire()
        except _inst.InstanceLockBusy as busy:
            log("✗ 已有引擎实例在运行（pid=%s，启动于 %s）—— 同一时刻只允许一个引擎。"
                % (busy.holder_pid or "?", busy.holder_started or "?"), audit=True)
            try:
                _st = json.loads(paths.engine_state_file().read_text(encoding="utf-8"))
                log("  发现入口：%s（engine.json，pid=%s）"
                    % (_st.get("url") or ("http://127.0.0.1:%s" % _st.get("port")),
                       _st.get("pid")), audit=True)
            except Exception:                     # noqa: BLE001 - 读不到就不说，别盖住主因
                pass
            log("  停掉旧的：hd2proxy shutdown   ·   调试要同时跑两个：--allow-multi", audit=True)
            return 4
        import atexit
        atexit.register(_inst_lock.release)

    # ---- 1. 读配置：旧 config.json 打底；有 profile 则用 profile 覆盖 ----------
    cfg = {}
    try:
        cfg = json.loads(Path(a.config).read_text(encoding="utf-8-sig"))
    except Exception as e:
        log("config 读取失败（用默认值继续）: %r" % e)
    cfg.setdefault("host", certs.DEFAULT_HOST)
    cfg.setdefault("listenIp", "")
    cfg.setdefault("port", 443)

    profile = None
    spec = None
    profile_name = None
    profile_path = Path(a.profile) if a.profile else None
    if profile_path:
        from . import config as _config
        profile = _config.load_profile_file(profile_path)
        profile_name = profile.get("name") or profile_path.stem
        try:
            _catdoc_for_spec = json.loads(Path(a.catalog).read_text(encoding="utf-8"))
        except Exception as e:
            log("变种目录读取失败（变种计划可能为空）: %r" % e)
            _catdoc_for_spec = None
        spec = _config.to_engine_spec(profile, _catdoc_for_spec)
        _log_unlock_all(spec)
        _log_customize(spec)
        _log_customize_put(spec)
        cfg["host"] = spec.host or cfg["host"]
        if spec.listen_ip:
            cfg["listenIp"] = spec.listen_ip
        if spec.port:
            cfg["port"] = spec.port
        if spec.crl_port:
            cfg["crlPort"] = spec.crl_port
        cfg["passthrough"] = spec.passthrough
        cfg["verbose"] = spec.verbose
        if getattr(spec, "socks", ""):
            cfg["socks"] = spec.socks
        log("profile: %s (%s)" % (profile_name, profile_path), audit=True)

    if a.allow_loopback:
        cfg["allowLoopback"] = True
    if a.listen_ip:
        cfg["listenIp"] = a.listen_ip
    if a.port:
        cfg["port"] = int(a.port)
    if a.passthrough:
        cfg["passthrough"] = True
    logutil.VERBOSE = bool(a.verbose or cfg.get("verbose"))

    host = cfg["host"]
    listen_ip = cfg.get("listenIp") or ""
    port = int(cfg.get("port", 443))
    crl_port = int(cfg.get("crlPort", 8080))

    # ---- 2. 监听 IP：不能是回环（19411 之后客户端拒绝回环连接） ---------------
    if not listen_ip or str(listen_ip).strip().lower() == "auto":
        try:
            from . import sysprobe
            listen_ip = sysprobe.resolve_listen_ip("auto")
        except Exception as e:      # 模块缺失或探测失败：用 UDP 出口地址兜底
            try:
                _s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                _s.connect(("223.5.5.5", 80))
                listen_ip = _s.getsockname()[0]
                _s.close()
            except Exception:
                log("PREFLIGHT FAIL: 无法确定监听 IP（%r）；用 --listen-ip 指定非回环网卡 IP" % e)
                return 4
        cfg["listenIp"] = listen_ip
    elif listen_ip.startswith(("127.", "0.")) and not cfg.get("allowLoopback"):
        log("PREFLIGHT FAIL: listenIp=%r 是回环地址 —— 新版客户端会拒绝连接。"
            "请换成本机非回环网卡 IP（ipconfig 查看）" % listen_ip)
        return 4

    # ---- 3. 证书：按需自动续期 + preflight -----------------------------------
    cert_dir = Path(a.cert_dir)
    cert_dir.mkdir(parents=True, exist_ok=True)
    # 证书里写死的 CRL 端口**优先于配置**：Schannel 按 CDP 去取吊销列表，服务听在别处
    # 就断握手（2026-12-12 实测：CDP 18080 / 服务 8080 → 游戏 Error 35，而引擎自检全绿）。
    try:
        _cdp_port = certs.crl_port_from_cert(cert_dir)
    except Exception:                       # noqa: BLE001 - 解析失败不影响启动
        _cdp_port = None
    if _cdp_port and int(_cdp_port) != int(crl_port):
        log("⚠ 证书的 CRL 分发点是 %d，配置写的是 %d —— 以证书为准"
            "（否则客户端取不到 CRL，表现为 Error 35 / TLS REJECTED）"
            % (int(_cdp_port), int(crl_port)), audit=True)
        crl_port = int(_cdp_port)
        cfg["crlPort"] = crl_port
    # CRL 端口先探一次：8080 可能落在系统保留段里（Hyper-V / WSL / Docker），bind 会直接给
    # WinError 10013。以前这个异常没人接，引擎当场崩掉（2026-11-27 有用户报障）。
    # 端口定了才签证书 —— 证书里的 CRL 分发点（CDP）必须等于**真正监听**的端口。
    auto_renew = (spec.cert_auto_renew if spec is not None else False) and not a.no_auto_renew
    if crl_port:
        _want_crl = crl_port
        try:
            _picked, _crl_err = certs.pick_crl_port(crl_port)
        except Exception as e:                    # noqa: BLE001 - 探测失败不算致命
            _picked, _crl_err = crl_port, repr(e)
        if _picked is None:
            log("⚠ CRL 端口全部不可用（首选 %d：%s）—— 引擎继续启动，但客户端可能拒绝握手"
                % (_want_crl, _crl_err), audit=True)
            log("   → 看保留段：netsh int ipv4 show excludedportrange protocol=tcp", audit=True)
            log("   → 或改 profile 的 proxy.crl_port（GUI 设置页）", audit=True)
        elif int(_picked) != int(_want_crl):
            crl_port = int(_picked)
            cfg["crlPort"] = crl_port
            log("CRL 端口不可绑（%s）→ 改用 %d" % (_crl_err, crl_port), audit=True)
            if auto_renew:
                log("   证书将按新端口重签（CRL 分发点跟随端口）", audit=True)
            else:
                log("   ⚠ 自动续证已关闭：现有证书的 CRL 分发点仍是 %d —— 请重签一次"
                    "（GUI「签发/续期证书」或 hd2proxy.exe certs renew）" % _want_crl, audit=True)
    if auto_renew:
        try:
            _days = (spec.cert_days if spec is not None else certs.MAX_DAYS_DEFAULT)
            r = certs.ensure_session(cert_dir, host=host, days=_days, max_days=_days,
                                     min_remaining_hours=(spec.cert_min_remaining_hours
                                                          if spec is not None else 12.0),
                                     crl_port=crl_port)
            log("证书 %s（剩余 %s 小时）"
                % (r["action"], round(r.get("remaining_hours") or 0, 1)), audit=True)
        except Exception as e:
            log("证书自动续期失败: %r（继续用现有证书尝试）" % e)

    # ---- 3b. 证书信任自检：CA 不在根存储时，游戏会在 TLS 握手阶段直接断开 --------
    # 这个坑很隐蔽：证书文件、CRL、CRL 服务全正常，只是「CA 没装进受信任根存储」，
    # 客户端只会显示「与服务器通讯时出错」，日志里也只有 TLS REJECTED —— 所以启动时就喊出来。
    try:
        _cert = certs.cert_status(cert_dir, check_trust=True)
        if _cert.get("exists") and _cert.get("trusted") is False:
            log("⚠ 证书未受信任：当前 CA 不在受信任根存储（指纹 %s）"
                % ((_cert.get("trust_thumbprint") or "?")[:12],), audit=True)
            log("   → 游戏会报「与服务器通讯时出错」；修复：hd2proxy.exe install "
                "或 GUI「安装 / 修复」（一次 UAC 即可）")
    except Exception as e:                       # noqa: BLE001 - 自检失败不影响启动
        log("证书信任自检失败: %r（继续启动）" % e)

    # ---- 4. 目录 + 计划 ------------------------------------------------------
    try:
        catdoc = json.loads(Path(a.catalog).read_text(encoding="utf-8"))
    except Exception as e:
        log("PREFLIGHT FAIL: 变种目录读取失败 %r" % e)
        return 2
    base = catdoc.get("variants") or {}
    aliases = catdoc.get("aliases") or {}
    catalog = dict(base)
    for alias, target in aliases.items():
        if target in base:
            catalog[alias] = base[target]
    cfg["_aliases"] = aliases
    meta = catdoc.get("meta") or {}
    cfg["_meta"] = meta

    mod = Mod(cfg, catalog, meta)
    # 运输路线必须**开跑就说**：配了中转却打出 direct，等于「以为走了跳板其实没走」。
    # 写错则直接拒绝启动 —— 让它跑到「每个上游请求都失败」再查，代价大得多。
    # 顺序：这条是纯配置检查，**放在证书预检之前**（更便宜，且证书预检可能触发续证动作）。
    _route = relay.route_label(mod.socks)
    if _route.startswith("invalid("):
        log("PREFLIGHT FAIL: 上游运输配置写错 —— %s" % _route)
        log("拒绝启动（改 config/profile 的 socks，或把它清空走直连）")
        return 2
    if _route != "direct":
        log("上游运输：经 SOCKS5 中转 %s" % _route.split("://", 1)[-1], audit=True)
    problems = certs.preflight(host, cert_dir, mod.skipped)
    if problems:
        for p in problems:
            log("PREFLIGHT FAIL: " + p)
        log("拒绝启动（安全自检未通过）")
        return 2
    if not mod.plan and spec is None:
        log("提示：config.targets 为空 —— 注入内容完全由选择文件/profile 决定")

    # ---- 5. 起代理 ----------------------------------------------------------
    send_chain = (a.cert_mode == "ca" or certs._session_mode(cert_dir) == "ca")
    proxy = Proxy(mod, cert_dir, send_chain=send_chain, spec=spec)
    # ---- 5b. G2 存档层：profile 模式才启用；legacy 模式保持旧行为（不写盘） ----
    if spec is not None and (spec.saves or {}).get("enabled"):
        try:
            sv = spec.saves or {}
            # 身份未校验的首屏合并策略：默认 safe（防换号回声污染）；测试上游(mock/自建服)
            # 自动升到 full，保证「服务端给得少 ⇒ 存档层兜底」可验证。
            pv_mode = str(sv.get("preverify_merge") or "safe")
            if mod.upstream_test and pv_mode == "safe":
                pv_mode = "full"
            proxy.save = ActiveSave(wait_seconds=sv.get("wait_seconds", 1.2),
                                    strict=bool(sv.get("identity_strict", False)),
                                    preverify_merge=pv_mode)
            st = proxy.save.start()
            if st.get("origin") == "last":
                log("存档：首屏预绑定 %s（身份待 GetMotd 校验）" % st.get("save_id"), audit=True)
            else:
                log("存档：无历史档，先按 local 渲染（等身份到达后迁移）", audit=True)
        except Exception as e:                # noqa: BLE001 - 存档层失败不能挡住代理
            log("⚠ 存档层启动失败（继续以无存档模式运行）：%r" % e)
            proxy.save = None
    rotate_logs()
    srv = None
    last_err = None
    for attempt in range(1, 11):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # 独占绑定：SO_REUSEADDR 在 Windows 上允许「抢占」正在监听的端口
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            s.bind((listen_ip, port))
            srv = s
            break
        except OSError as e:
            last_err = e
            s.close()
            if attempt == 1:
                log("bind %s:%d 失败（%r），重试最多 5 秒…" % (listen_ip, port, e))
            time.sleep(0.5)
    if srv is None:
        log("BIND FAIL %s:%d -> %r" % (listen_ip, port, last_err))
        for who in port_owner_report(port):
            log("  占用者: " + who)
        log("  端口被别的程序占了（旧代理/加速器/其它代理软件）。也可以换监听网卡。")
        return 3
    srv.listen(64)
    # CRL 服务是 Schannel 的必需项，但**绑不上绝不能把引擎带崩**（10013 只在个别人机器上出现，
    # 为此丢掉整个引擎毫无意义）：serve_crl 内部已降级成告警，这里再兜一层。
    try:
        crl_srv = certs.serve_crl(cert_dir, crl_port)
    except Exception as e:                        # noqa: BLE001 - 兜底，绝不外抛
        crl_srv = None
        log("⚠ CRL 服务启动失败（%r）—— 引擎继续运行" % (e,), audit=True)

    ctx = EngineContext(proxy, mod, spec, cert_dir=cert_dir, host=host,
                        listen_ip=listen_ip, port=port, crl_port=crl_port,
                        profile_path=profile_path, profile_name=profile_name)
    log("=" * 60)
    # 这里的 mode 指**读配置的方式**（profile / legacy），与 /status 的 mode（改写 / 直通）
    # 是两个维度 —— 同一个词两处含义不同，实机上把人绕晕过，所以改名叫 config。
    log("hd2proxy engine  host=%s  listen=%s:%d  passthrough=%s  config=%s"
        % (host, listen_ip, port, mod.passthrough,
           "profile" if spec is not None else "legacy"), audit=True)
    # 启动自检：hosts 与当前监听 IP 不一致（缺失/被加速器注释/指向旧 IP）时**当场说清楚**，
    # 否则现场只会看到游戏报「与服务器通讯时出错」，看不出是 hosts 被注释了。
    try:
        advice = diagnostics.hosts_startup_advice(hosts_mod.read_hosts(), listen_ip)
    except Exception as exc:                    # noqa: BLE001 - 只读检查失败不影响启动
        advice = ["hosts 检查失败（%r）—— 请确认 hosts 指向 %s" % (exc, listen_ip)]
    for line in advice:
        log("⚠ " + line, audit=True)
    log("plan: %s" % json.dumps(mod.describe(), ensure_ascii=False), audit=True)
    if spec is not None and spec.status_plan is not None:
        log("profile plan: %s" % json.dumps(
            {str(k): v.get("variants") for k, v in spec.status_plan.items()},
            ensure_ascii=False), audit=True)

    # ---- 6. 控制面 ----------------------------------------------------------
    control_port = a.control_port
    if a.no_control:
        control_port = 0
    elif control_port < 0:
        control_port = (spec.control_port if spec is not None else 0) or 17897
    if control_port:
        try:
            from . import control as _control
            def _reload_profile(profile_doc):
                """控制面热重载：重建 spec 并替换指针（不重启、不断开游戏连接）。"""
                new_spec = _config.to_engine_spec(profile_doc, _catdoc_for_spec)
                _log_unlock_all(new_spec)
                proxy.spec = new_spec
                mod.passthrough = bool(new_spec.passthrough)
                logutil.VERBOSE = bool(new_spec.verbose or logutil.VERBOSE)
                # 存档层：wait_seconds / identity_strict 可热改；enabled 需要重启引擎
                if proxy.save is not None:
                    sv = new_spec.saves or {}
                    try:
                        proxy.save.wait_seconds = max(
                            0.0, float(sv.get("wait_seconds", proxy.save.wait_seconds)))
                        proxy.save.strict = bool(sv.get("identity_strict", proxy.save.strict))
                        _pv = str(sv.get("preverify_merge") or proxy.save.preverify_merge)
                        if mod.upstream_test and _pv == "safe":
                            _pv = "full"
                        proxy.save.preverify_merge = (
                            _pv if _pv in ("safe", "full", "off")
                            else proxy.save.preverify_merge)
                    except (TypeError, ValueError):
                        pass
                    if not sv.get("enabled", True):
                        log("⚠ profile 关闭了 saves.enabled：存档层需重启引擎才停用（本次继续生效）")
                active = [k for k, v in (
                    ("warinfo", new_spec.warinfo), ("status_extra", new_spec.status_extra),
                    ("status_plan", new_spec.status_plan), ("inventory", new_spec.inventory),
                    ("items", new_spec.items), ("customize", new_spec.customize),
                    ("saves", (new_spec.saves or {}).get("enabled")),
                    ("capture", (new_spec.capture or {}).get("enabled"))) if v]
                log("profile 热重载: %s · passthrough=%s · 生效钩子=%s"
                    % (profile_doc.get("name") or "?", new_spec.passthrough,
                       ",".join(active) or "(none)"), audit=True)
                return {"ok": True, "hot": True, "passthrough": new_spec.passthrough,
                        "active_hooks": active, "warnings": new_spec.warnings}

            ctx.reload_cb = _reload_profile
            ctx.control = _control.start(ctx, port=control_port,
                                         multi=bool(a.allow_multi))
            log("控制面 http://127.0.0.1:%d （token 在 %s）"
                % (ctx.control.port, paths.engine_state_file()), audit=True)
        except Exception as e:
            log("控制面启动失败（不影响代理）: %r" % e)

    # ---- 7. 运行 ------------------------------------------------------------
    try:
        paths.LOGDIR.mkdir(parents=True, exist_ok=True)
        paths.PROXY_PID.write_text(str(os.getpid()), encoding="utf-8")
    except Exception as e:
        log("pid file write failed: %r" % e)

    def _cleanup():
        try:
            if paths.PROXY_PID.read_text(encoding="utf-8").strip() == str(os.getpid()):
                paths.PROXY_PID.unlink()
        except Exception:
            pass
        try:
            if ctx.control is not None:
                ctx.control.stop()
        except Exception:
            pass
        try:
            if proxy.save is not None:
                proxy.save.close()
        except Exception:
            pass

    import atexit
    atexit.register(_cleanup)

    srv.settimeout(0.5)
    while not ctx.shutdown.is_set():
        try:
            conn, addr = srv.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        t = threading.Thread(target=proxy.handle, args=(conn, addr), daemon=True)
        t.start()
    log("engine 退出（pid %d）" % os.getpid(), audit=True)
    try:
        srv.close()
    except Exception:
        pass
    if crl_srv is not None:
        try:
            crl_srv.shutdown()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
