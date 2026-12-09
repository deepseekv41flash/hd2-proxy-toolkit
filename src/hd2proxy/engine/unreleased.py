"""未上架内容补录：把「客户端已有战备行、服务端目录却没有」的内容补进目录 + 库存。

背景（2026-12-09 实测）：未发布的战备在客户端数据表里是**完整行**，缺的只是
`/api/Progression/items` 里的目录条目和 `/api/Progression/inventory` 里的拥有行。
补法 = 克隆同族已存在的 cat10 行、把 `itemId` 与 `mixId` 同时改成新 id（见 `hooks/items.py`）。

两条已知限制（都写进了数据表，不要靠猜）：

* **卡片标题在客户端**：战备行 `+0x28` 的显示名 locid 没有文案时，客户端不渲染卡片
  ⇒ 本 build 的 9 条 BUZZARD 只有 5 条有文案、能出卡，其余 3 条注入也不出卡。
* **补弹行不单独出卡**：BUZZARD REARM 由各打击行的 `+0xC8` 补弹链带进局内战备栏，
  不需要目录行（有文案也不单独出卡）。

数据表：`data/catalogs/unreleased_stratagems.json`
启用开关：profile `inventory.unlock_unreleased`（默认 true，仅在 `unlock_all` 打开时生效；
显式给了 `items.add` 时以显式配置为准）。
"""

import json

from . import paths

TABLE_PATH = paths.CATALOGS_DIR / "unreleased_stratagems.json"

_cache = {"path": None, "doc": None}


def load(path=None) -> dict:
    """读补录表（按路径缓存）。

    表缺失或损坏时返回 `{}` 而不是抛异常 —— 补录是可选增强，不能因为它让引擎起不来。
    """
    p = str(path or TABLE_PATH)
    if _cache["path"] == p and _cache["doc"] is not None:
        return _cache["doc"]
    doc = {}
    try:
        with open(p, encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            doc = raw
    except Exception:                                     # noqa: BLE001
        doc = {}
    _cache["path"] = p
    _cache["doc"] = doc
    return doc


def _families(doc) -> list:
    fams = (doc or {}).get("families")
    return [f for f in fams if isinstance(f, dict)] if isinstance(fams, list) else []


def _as_int(v):
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 0
    return n if n > 0 else 0


def members(doc=None, include_hidden=False) -> list:
    """展开表里的家族成员 → `[{itemId, template, title, family}]`（只含会被注入的行）。

    `include_hidden=True` 时连 `inject: false` 的条目一起返回（给预览/诊断用）。
    """
    doc = doc if doc is not None else load()
    out = []
    for fam in _families(doc):
        fam_tmpl = _as_int(fam.get("template"))
        rows = fam.get("members")
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            item_id = _as_int(row.get("itemId"))
            if not item_id:
                continue
            if not row.get("inject") and not include_hidden:
                continue
            out.append({
                "itemId": item_id,
                "template": _as_int(row.get("template")) or fam_tmpl,
                "title": row.get("title") or "",
                "family": str(fam.get("key") or fam.get("name") or ""),
            })
    return out


def catalog_adds(doc=None, include_hidden=False):
    """→ `{"template": T, "add": [{"id": itemId, "template": T_i}, ...]}`；无条目时 None。"""
    rows = members(doc, include_hidden=include_hidden)
    if not rows:
        return None
    doc = doc if doc is not None else load()
    fams = _families(doc)
    default_tmpl = _as_int(fams[0].get("template")) if fams else 0
    return {
        "template": default_tmpl,
        "add": [{"id": r["itemId"], "template": r["template"] or default_tmpl} for r in rows],
    }


def inventory_mixids(doc=None, include_hidden=False) -> list:
    """→ 要补进库存的 mixId 列表（去重保序）。补录行的 `itemId == mixId`，所以直接用 itemId。"""
    seen, out = set(), []
    for r in members(doc, include_hidden=include_hidden):
        if r["itemId"] not in seen:
            seen.add(r["itemId"])
            out.append(r["itemId"])
    return out


def summary(doc=None) -> dict:
    """→ `{total, inject, hidden}`（给日志/预览报告用）。"""
    doc = doc if doc is not None else load()
    allrows = members(doc, include_hidden=True)
    live = members(doc, include_hidden=False)
    return {"total": len(allrows), "inject": len(live),
            "hidden": len(allrows) - len(live)}
