"""DSH-WRITE-CUSTOMIZE-V1：**请求侧**改写 `PUT /api/Progression/Items/Customize/v2`。

为什么必须是请求侧
------------------
配件状态是「**客户端自写 → 服务端持久化**」：客户端按武器逐条 PUT
`{mixId, modes[4], activeIndex, customizations:[{index, slots[8]}]}`，服务端存下来，
下次登录 GET 时返回。改 GET 响应只能骗客户端一次读（`hooks/inventory.py:customize_rewrite`
实测"送达不生效"）。要让改动**持久**，只能让服务端存下我们的值 ⇒ 改客户端发出去的那条 PUT。

服务端语义（2026-12-02 实测，勿推翻）
------------------------------------
* **merge**：modes-only PUT（body **没有** `customizations`）之后，该武器的 `customizations`
  原样保留。隔离证据：某武器连发 6 条 modes-only PUT，其后 2 秒内 5 次 GET 里 slots 仍是
  完整的上一版值（未清空）；反证：若为 replace，玩家每次切射击模式都会清空自己的预设，
  那是全局 bug。
* **preset 级语义未观测**：真实记录只有 1 个 preset（`customizations:[{index:0,…}]`），
  "只带 index 0 是否删掉 index 1/2"没有证据 ⇒ 本模块坚持**读-改-写全量**。
* **未知（别当已知）**：服务端是否校验 optionId 归属/合法性 —— 影响"能写什么"，
  不影响"能不能写"。

三道闸（写的是别人的存档，一道都不能省）
----------------------------------------
1. **缓存完整性**：写入用的 baseline 只能来自「引擎亲眼见过的记录」——
   每次 `GET Customize/v2` 响应、每条**带 customizations 的 PUT body** 都刷新缓存；
2. **无缓存不改写**：拿不到 baseline 就放行原始请求（fail-open）+ 日志，
   宁可这次不生效，也不用缺失/来路不明的数据去构造全量 body；
3. **写出前不变量断言**：构造出的 body 里，**除目标槽外**每个槽都必须等于 baseline；
   不等就放弃改写、放行原 body、记日志。

设计约束：本模块**不认识任何具体武器/槽/附件 id**（一切来自配置 `spec["edits"]`），
也**不依赖游戏 build / RVA / 签名 / 模块偏移** —— 只认这条 HTTP 路径与它的 JSON 形状，
所以游戏更新不会让它失效：这是它相对内存补丁的根本优势。
"""

import json
import time

PATH_MARK = "/api/Progression/Items/Customize/v2"
SLOT_COUNT = 8

# ★ 编号只此一套：`slots` 是 **0-based 数组下标**，配置里的 key 也是这个下标。
#   实测对应关系（客户端 slots 数组顺序）：0=下挂 1=光学 2=? 3=? **4=弹匣/散热** 5/6/7=未用。
#   例：LAS-22 的 slots = [0xD9A3531E, 0x322A9233, 0x80FBE63D, 0xD65DC159, 0x53120A73, 0, 0, 0]
#       ⇒ 散热器在 **下标 4**（人读的"第 5 个槽"）。代码/日志/配置一律只用下标，禁止再写"slot5"。
SLOT_HEATSINK = 4

# 跳过原因（调用方据此决定日志与计数）
R_OFF, R_PATH, R_PARSE, R_NOEDIT = "off", "not-path", "parse", "no-edit"
R_NOCACHE, R_NOCHANGE, R_ASSERT, R_OK = "no-cache", "no-change", "assert", "ok"


def is_path(path) -> bool:
    """精确匹配这条 PUT 的路径（忽略 query）。"""
    return str(path or "").split("?", 1)[0].rstrip("/") == PATH_MARK


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _norm_slots(raw) -> list:
    """槽数组规整成 8 位 int（短了补 0，长了截断）。"""
    out = [_int(v, 0) for v in (raw if isinstance(raw, list) else [])[:SLOT_COUNT]]
    return out + [0] * (SLOT_COUNT - len(out))


def _norm_customs(raw) -> list:
    out = []
    for c in raw if isinstance(raw, list) else []:
        if not isinstance(c, dict):
            continue
        out.append({"index": _int(c.get("index"), 0), "slots": _norm_slots(c.get("slots"))})
    return out


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _norm_record(it, src) -> dict:
    raw = it.get("customizations") if isinstance(it, dict) else None
    lens = [len(c.get("slots") or []) for c in raw] if isinstance(raw, list) else []
    return {"modes": [_int(v, 0) for v in (it.get("modes") or [])][:4],
            "activeIndex": _int(it.get("activeIndex"), 0),
            "customizations": _norm_customs(raw),
            # 规范化会把短数组补零 ⇒ 原始长度必须单独留证（否则"长度不是 8"永远看不出来）
            "lens": lens,
            "src": src, "ts": _now()}


def mix_of(doc) -> int:
    if not isinstance(doc, dict):
        return 0
    mid = doc.get("mixId") if doc.get("mixId") is not None else doc.get("mixId32")
    return _int(mid, 0)


# ---- 闸 1：缓存刷新（GET 响应 / 带 customizations 的 PUT body 两个观测点） --------
def remember(cache: dict, doc) -> int:
    """记下 `GET Items/Customize/v2` **响应**里的全部武器记录。返回条数。"""
    items = doc.get("items") if isinstance(doc, dict) else None
    if not isinstance(items, list):
        return 0
    n = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        mid = _int(it.get("mixId32") if it.get("mixId32") is not None else it.get("mixId"), 0)
        if mid <= 0:
            continue
        cache[mid] = _norm_record(it, "get")
        n += 1
    return n


def remember_from_put(cache: dict, doc) -> int:
    """记下一条 **PUT body** 里的记录（客户端自报的最新状态）。返回 0/1。"""
    mid = mix_of(doc)
    if mid <= 0 or not isinstance(doc, dict) or "customizations" not in doc:
        return 0
    cache[mid] = _norm_record(doc, "put")
    return 1


# ---- 配置匹配 ---------------------------------------------------------------
def _edit_for(spec, mix):
    if not isinstance(spec, dict) or not spec.get("enabled"):
        return None
    for edit in spec.get("edits") or []:
        if not isinstance(edit, dict) or _int(edit.get("mixId"), 0) != mix:
            continue
        if edit.get("clearPresets"):
            return edit
        slots = edit.get("slots") or {}
        if isinstance(slots, dict) and slots:
            return edit
    return None


# ---- 闸 2/3：plan + 断言 -----------------------------------------------------
def plan(body, spec, cache):
    """算出这条 PUT 要写成什么（**不改 body**）。返回 ``(plan|None, reason)``。

    plan = ``{"mixId","before","after","slot","from","to","cache_src","cache_ts"}``
    """
    if not isinstance(spec, dict) or not spec.get("enabled"):
        return None, R_OFF
    if not isinstance(body, (bytes, bytearray)) or not body:
        return None, R_PATH
    try:
        doc = json.loads(bytes(body).decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return None, R_PARSE
    if not isinstance(doc, dict):
        return None, R_PARSE
    mix = mix_of(doc)
    if mix <= 0:
        return None, R_PARSE
    edit = _edit_for(spec, mix)
    if edit is None:
        return None, R_NOEDIT

    # baseline 从哪来：本次 body 若自报 customizations 就用它（最新），否则只用缓存
    cached = cache.get(mix) if isinstance(cache, dict) else None
    if "customizations" in doc:
        base = _norm_record(doc, "put")
    elif isinstance(cached, dict) and cached.get("modes"):
        # 缓存里**有这把武器的记录**就用它；customizations 为空也照样可用 ——
        # 那表示服务端当前没有预设（没有槽值需要保护），此时新建 preset 是安全的最小改动。
        base = {"modes": list(cached.get("modes") or []),
                "activeIndex": _int(cached.get("activeIndex"), 0),
                "customizations": _norm_customs(cached.get("customizations")),
                "lens": list(cached.get("lens") or []),      # ★ 原始槽长要跟着 base 走
                "src": cached.get("src") or "get", "ts": cached.get("ts")}
    else:
        # 闸 2：**完全没有**这把武器的观测记录 ⇒ 不碰（我们不知道它有哪些槽值，
        # 拿全 0 去构造全量 body 会静默清掉用户已有的配件）
        return None, R_NOCACHE
    if not base["modes"]:
        return None, R_NOCACHE

    active = _int(base["activeIndex"], 0)
    if edit.get("clearPresets"):
        # 还原用：把该武器的预设清空（服务端记录回到"没有预设"⇒ 客户端回落默认值）
        if not base["customizations"]:
            return None, R_NOCHANGE
        after = {"modes": list(base["modes"]), "activeIndex": active, "customizations": []}
        return ({"mixId": mix, "doc": doc, "before": base, "after": after,
                 "slot": -1, "from": len(base["customizations"]), "to": 0,
                 "cache_src": base.get("src"), "cache_ts": base.get("ts")}, R_OK)
    customs = [{"index": c["index"], "slots": list(c["slots"])} for c in base["customizations"]]
    fresh = not customs
    if fresh:
        if not edit.get("createIfMissing", True):
            return None, R_NOCHANGE          # 配置明确要求"不新建" ⇒ 这次没什么可写
        # 新建分支没有 baseline 可比（服务端本来就没有预设）⇒ 用更硬的形状断言代替闸 3：
        #   ① 只建**一组** preset，且 index == 0；
        #   ② 除目标槽外**其余 7 槽全为 0**（不能凭空造出别的配件）；
        #   ③ 若"客户端说没有预设、而缓存里却有**多组**预设"⇒ 状态自相矛盾（缓存可疑），不碰。
        _cached = cache.get(mix) if isinstance(cache, dict) else None
        if isinstance(_cached, dict) and len(_cached.get("customizations") or []) > 1:
            return None, R_ASSERT
        customs = [{"index": 0, "slots": [0] * SLOT_COUNT}]
    targets = customs if edit.get("allIndexes") else [c for c in customs if c["index"] == active]
    if not targets:
        targets = customs

    baseline = {(c["index"], i): v for c in customs for i, v in enumerate(c["slots"])}
    changes = []                     # [(槽下标, 旧值, 新值), ...] —— 支持一次改多个槽
    for c in targets:
        for key, val in (edit.get("slots") or {}).items():
            idx, oid = _int(key, -1), _int(val, 0)
            if not (0 <= idx < SLOT_COUNT) or oid <= 0:
                continue
            if c["slots"][idx] != oid:
                changes.append((idx, c["slots"][idx], oid))
                c["slots"][idx] = oid
    if not changes:
        return None, R_NOCHANGE

    changed_idx = {c[0] for c in changes}
    # 反向防护：baseline 里任何 preset 的**原始**槽数组长度不是 8 ⇒ 数据形状不对，拒绝
    if any(int(n) != SLOT_COUNT for n in (base.get("lens") or [SLOT_COUNT])):
        return None, R_ASSERT
    # 反向防护：body 自报的 customizations 与缓存不一致（非目标槽）⇒ 我们的 baseline 可能过期，
    # 宁可不写也不要用过期数据整体回写（闸 2 的同类风险，只是触发条件更隐蔽）。
    _cfg_idx = {_int(k, -1) for k in (edit.get("slots") or {})}
    if ("customizations" in doc and isinstance(cached, dict)
            and cached.get("customizations") and _int(cached.get("mixId", mix), mix) == mix):
        _b = slots_of_record({"customizations": _norm_customs(doc.get("customizations")),
                              "activeIndex": _int(doc.get("activeIndex"), 0)})
        _c = slots_of_record(cached)
        if any(_b[i] != _c[i] for i in range(SLOT_COUNT) if i not in _cfg_idx):
            return None, R_ASSERT
    if fresh:
        # 新建分支的硬形状断言（没有 baseline 可用）
        if len(customs) != 1 or _int(customs[0].get("index"), -1) != 0:
            return None, R_ASSERT
        if any(v for i, v in enumerate(customs[0]["slots"]) if i not in changed_idx):
            return None, R_ASSERT
    # 闸 3：除**被改的槽**外，每个槽都必须与 baseline 完全一致；长度也必须仍是 8
    for c in customs:
        if len(c["slots"]) != SLOT_COUNT:
            return None, R_ASSERT
        for i, v in enumerate(c["slots"]):
            if i in changed_idx:
                continue
            if baseline.get((c["index"], i)) != v:
                return None, R_ASSERT
    after = {"modes": list(base["modes"]), "activeIndex": active, "customizations": customs}
    return ({"mixId": mix, "doc": doc, "before": base, "after": after,
             "changes": [{"slot": i, "from": f, "to": t} for i, f, t in changes],
             "slot": changes[0][0], "from": changes[0][1], "to": changes[0][2],
             "cache_src": base.get("src"), "cache_ts": base.get("ts")}, R_OK)


def apply(body, spec, cache):
    """按 plan 生成新 body。返回 ``(new_body|None, plan|None, reason)``；异常一律 fail-open。"""
    try:
        info, reason = plan(body, spec, cache)
    except Exception:                    # noqa: BLE001 - 我们的 bug 不该断别人的请求
        return None, None, R_ASSERT
    if not info:
        return None, None, reason
    try:
        # 以入站 body 为底（保留 mixId 以及将来可能新增的字段），只替换我们要写的那几项
        out = dict(info.get("doc") or {})
        out["mixId"] = info["mixId"]
        out.pop("mixId32", None)          # 入站用的是 mixId；避免同时出现两个键
        out["modes"] = info["after"]["modes"]
        out["activeIndex"] = info["after"]["activeIndex"]
        out["customizations"] = info["after"]["customizations"]
        payload = json.dumps(out, separators=(",", ":"), ensure_ascii=False)
        return payload.encode("utf-8"), info, R_OK
    except Exception:                    # noqa: BLE001
        return None, None, R_ASSERT


def fmt_slots(slots) -> str:
    """把一次 8 槽数组格式化成 ``下标:0xHEX(dec)`` 便于一眼核对错位（0-based）。"""
    out = []
    for i, v in enumerate(_norm_slots(slots)):
        out.append("%d:0x%08X(%d)" % (i, _int(v), _int(v)))
    return "[" + ", ".join(out) + "]"


def slots_of_record(record) -> list:
    """取一条记录里 activeIndex 那一组 preset 的 8 槽（没有则全 0）。"""
    if not isinstance(record, dict):
        return [0] * SLOT_COUNT
    presets = record.get("customizations") or []
    active = _int(record.get("activeIndex"), 0)
    for c in presets:
        if _int(c.get("index"), 0) == active:
            return _norm_slots(c.get("slots"))
    return _norm_slots(presets[0].get("slots")) if presets else [0] * SLOT_COUNT
