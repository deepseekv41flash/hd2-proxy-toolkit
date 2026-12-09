"""新 build 内容侦察（只读旁路）：**新增物品 / 新增星球效果 / 新增服务端配置**。

四条监控线（都是「观测」，不改写任何流量；失败只记日志，绝不影响转发）：

  items    `/api/Progression/items`            服务端物品目录（全量行）
  status   `/api/WarSeason/801/Status`         星球生效效果（planetActiveEffects）
  gwe      `/api/WarSeason/GalacticWarEffects` 效果定义表（比离线 effects.json 更权威）
  config   `/api/Configuration/GameClient`     服务端特性开关 / override

为什么需要（2026-12-08 实测出来的三个缺口）：

  * 物品：目录运行时已全量落盘，但没人算「哪些行是新的」——离线 `data/catalogs/items.json`
    冻结在 2026-11-18（3062 行）。实测 12-07→12-08 目录 3108 → 3109 行
    （新增 itemId=1091031176 外观 cat3），当时**没有任何提示**，人工 diff 才发现。
  * 星球效果：`planetActiveEffects` 以前只用于改写、**从不落盘**；离线 `effects.json` 冻结在
    312 条 ⇒ 新效果 id 不可见。实测线上 GWE 有 317 条，离线表缺 1432–1436 五个 id。
  * 服务端配置：`Configuration/GameClient` 从来没存过 → 2026-12-08 新 build 上架时，
    **这份配置是服务端唯一变化的东西**（featureConfiguration 22→23、onlineOverride 94→97），
    没有基线就完全看不见。

关键实测（2026-12-08，决定了 `--live` 能做）：
  上面四个端点里的三个 + Status/GWE **全部免登录**：
  直拉 `/api/Progression/items` 得到 3109 行，与游戏内经过代理抓到的响应
  **规范化后完全相同**；`Configuration/GameClient` 同样完全相同。
  ⇒ 侦察可以**不开游戏**、也不用等客户端 build 变化，直接轮询服务端。

做法：
  * 每类按内容建轻量基线（items 按 itemId、效果按 effectId、GWE 按 id、配置按 section+id32），
    内容变了才比一次 → added / removed / changed，并用离线目录标注「有没有名字」（没有就留 None，**不猜**）。
  * 首次抓取只建基线，**不把全部行报成「新增」**。
  * 基线 / 最近 diff 落 `runtime/content_watch/`；只存判据，不存账号与库存。

用法（CLI）：

    python -m hd2proxy content-watch              # 读运行期基线 + 最近 diff
    python -m hd2proxy content-watch --live       # 免游戏直拉四个端点，先更新再报告
    python -m hd2proxy content-watch --scan       # 用盘上最近两代 items 快照对比
    python -m hd2proxy content-watch --items 旧.json 新.json
"""

import hashlib
import json
import threading
import time

from . import httpio, paths
from .logutil import log, log_throttled

# 一次最多在落盘/报告里列多少条（真实条数另记 counts，不丢信息）
MAX_REPORT_ROWS = 200

# 四路监控：(kind, 端点, 基线文件名, 最近 diff 文件名)
WATCHES = {
    "items": (paths.ITEMS_PATH, "items_baseline.json", "last_items_diff.json"),
    "status": (paths.STATUS_MARK, "status_baseline.json", "last_status_diff.json"),
    "gwe": (paths.GWE_PATH, "gwe_baseline.json", "last_gwe_diff.json"),
    "config": (paths.GAMECLIENT_PATH, "gameclient_baseline.json",
               "last_gameclient_diff.json"),
}
DIFF_LOG = "diffs.jsonl"

# GameClient 配置里按 id32 比对的 section（其余 section 整体比对）
CONFIG_SECTIONS = ("featureConfiguration", "matchMakingConfiguration",
                   "matchMakingProperties", "onlineOverrideConfiguration",
                   "pollingConfiguration")

_lock = threading.Lock()
_cache = {"items": None, "status": None, "gwe": None, "config": None}
_catalog_cache = None


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _dir():
    d = paths.CONTENT_WATCH_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def _p(name):
    return paths.CONTENT_WATCH_DIR / name


def _read_json(p, default=None):
    try:
        with open(str(p), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def _write_json(name, obj, indent=1):
    p = _p(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    if indent:
        text = json.dumps(obj, ensure_ascii=False, indent=indent)
    else:
        text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(p)


def _canon(obj):
    blob = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _append_log(rep):
    try:
        with open(str(_p(DIFF_LOG)), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rep, ensure_ascii=False) + "\n")
    except Exception:
        pass


def reset_cache():
    """清内存缓存（单元测试 / 热重载用）。"""
    global _catalog_cache
    with _lock:
        for k in _cache:
            _cache[k] = None
        _catalog_cache = None


# --------------------------------------------------------------------------- #
# 离线目录（只用于标注，读不到就一律留空，绝不编造）
# --------------------------------------------------------------------------- #
def _load_category_labels():
    """`progressionCategory` → 中文类别标签（证据出处见 catalog_names_resolved.json）。"""
    out = {}
    try:
        doc = _read_json(paths.DATA_DIR / "sources" / "catalog_names_resolved.json", {}) or {}
        for k, v in (doc.get("category_meaning") or {}).items():
            if not isinstance(v, dict):
                continue
            txt = v.get("zh") or v.get("label") or ""
            short = txt.split("（")[0].split("：")[0].split("(")[0].strip()
            if short:
                out[int(k)] = short
    except Exception:
        pass
    return out


def catalogs():
    """懒加载离线目录索引：items（itemId/mixId → 行）、effects（effectId → 行）、类别标签。"""
    global _catalog_cache
    if _catalog_cache is not None:
        return _catalog_cache
    items, effects = {}, {}
    try:
        doc = _read_json(paths.CATALOGS_DIR / "items.json", {}) or {}
        for r in (doc.get("items") if isinstance(doc, dict) else doc) or []:
            if not isinstance(r, dict):
                continue
            for k in ("item_id", "mix_id"):
                v = r.get(k)
                if isinstance(v, int):
                    items.setdefault(v, r)
    except Exception:
        pass
    try:
        doc = _read_json(paths.CATALOGS_DIR / "effects.json", {}) or {}
        for r in (doc.get("items") if isinstance(doc, dict) else doc) or []:
            if isinstance(r, dict) and isinstance(r.get("effect_id"), int):
                effects[r["effect_id"]] = r
    except Exception:
        pass
    _catalog_cache = {"items": items, "effects": effects, "labels": _load_category_labels()}
    return _catalog_cache


def cat_label(cat):
    if not isinstance(cat, int):
        return None
    return catalogs()["labels"].get(cat) or ("cat%d" % cat)


def annotate_item(row):
    """给一条目录行补「离线目录里有没有 / 叫什么 / 什么类别」——查不到就留 None。"""
    hit = None
    idx = catalogs()["items"]
    for k in ("itemId", "mixId"):
        v = row.get(k)
        if isinstance(v, int) and v in idx:
            hit = idx[v]
            break
    return {
        "itemId": row.get("itemId"),
        "mixId": row.get("mixId"),
        "parentId": row.get("parentId"),
        "progressionCategory": row.get("progressionCategory"),
        "category_label": cat_label(row.get("progressionCategory")),
        "requiredLevel": row.get("requiredLevel"),
        "known_offline": bool(hit),
        "name": (hit or {}).get("name"),
        "name_source": (hit or {}).get("name_source"),
    }


def annotate_effect(eid):
    row = catalogs()["effects"].get(eid) or {}
    return {"id": eid,
            "known_offline": bool(row),
            "name": row.get("name") or row.get("label") or row.get("display_name"),
            "kind": row.get("kind_label")}


def unknown_effect_ids(ids):
    """返回 (`ids` 里不在离线 effects.json 的那些) 的标注列表。"""
    known = catalogs()["effects"]
    return [annotate_effect(i) for i in sorted(ids) if i not in known]


# --------------------------------------------------------------------------- #
# 抽取 / diff（纯函数）
# --------------------------------------------------------------------------- #
def effect_map(status_doc):
    """Status → `{星球 index: [galacticEffectId, ...]}`（去重升序）。只取 planetActiveEffects。"""
    out = {}
    if not isinstance(status_doc, dict):
        return out
    for row in status_doc.get("planetActiveEffects") or []:
        if not isinstance(row, dict):
            continue
        pi, eid = row.get("index"), row.get("galacticEffectId")
        if isinstance(pi, int) and isinstance(eid, int):
            bucket = out.setdefault(pi, [])
            if eid not in bucket:
                bucket.append(eid)
    return {k: sorted(v) for k, v in sorted(out.items())}


def _item_key(row):
    """目录行的唯一键：**优先 mixId**（实测 3109/3109 唯一），退 itemId。

    为什么不能只用 itemId：附件共享 optionId（实测同一 itemId 最多出现 39 行），
    按 itemId 建索引会把行折叠掉 —— 2026-12-08 正控当场抓到（3108 行被算成 1862 行）。
    """
    if isinstance(row.get("mixId"), int):
        return ("mix", row["mixId"])
    if isinstance(row.get("itemId"), int):
        return ("item", row["itemId"])
    return None


def _normalize_emap(m):
    """把落盘再读回的 `{星球: [effectId]}` 规整回 int 键 / int 值。

    为什么必须做：JSON 对象的键只能是字符串 ⇒ 基线落盘后 `88` 变成 `"88"`；
    直接和本次的 int 键比，会把**每一颗星都判成"新出现的星球"**
    （2026-12-09 实测：重启后 status 基线误报"新星 88 颗"，就是这个原因）。
    """
    out = {}
    for k, v in (m or {}).items():
        try:
            pi = int(k)
        except (TypeError, ValueError):
            continue
        ids = []
        for x in v or []:
            try:
                xi = int(x)
            except (TypeError, ValueError):
                continue
            if xi not in ids:
                ids.append(xi)
        out[pi] = sorted(ids)
    return out


def diff_items(prev_rows, cur_rows):
    """目录行集 diff（按 mixId 建键、退 itemId）。"""
    def _idx(rows):
        out = {}
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            k = _item_key(r)
            if k is not None:
                out[k] = r
        return out

    prev, cur = _idx(prev_rows), _idx(cur_rows)
    keys = sorted(cur, key=lambda k: (k[0], k[1]))
    added = [annotate_item(cur[k]) for k in keys if k not in prev]
    removed = [annotate_item(prev[k]) for k in sorted(prev, key=lambda k: (k[0], k[1]))
               if k not in cur]
    changed = []
    for k in keys:
        if k not in prev or prev[k] == cur[k]:
            continue
        a, b = prev[k], cur[k]
        fields = {f: {"from": a.get(f), "to": b.get(f)}
                  for f in sorted(set(a) | set(b)) if a.get(f) != b.get(f)}
        changed.append({"mixId": b.get("mixId"), "itemId": b.get("itemId"), "fields": fields})
    return {"added": added, "removed": removed, "changed": changed,
            "prev_rows": len(prev), "cur_rows": len(cur)}


def diff_effects(prev_map, cur_map):
    """星球效果集合 diff：新增/消失 id、新星球、逐星球增删。"""
    prev_map = prev_map or {}
    cur_map = cur_map or {}
    prev_ids = {i for v in prev_map.values() for i in v}
    cur_ids = {i for v in cur_map.values() for i in v}
    planet_changes = []
    for pi in sorted(set(prev_map) & set(cur_map)):
        a, b = set(prev_map[pi]), set(cur_map[pi])
        if a != b:
            planet_changes.append({"index": pi,
                                   "added": sorted(b - a), "removed": sorted(a - b)})
    return {"added_ids": sorted(cur_ids - prev_ids),
            "removed_ids": sorted(prev_ids - cur_ids),
            "new_planets": sorted(set(cur_map) - set(prev_map)),
            "planet_changes": planet_changes,
            "prev_planets": len(prev_map), "cur_planets": len(cur_map),
            "prev_ids": len(prev_ids), "cur_ids": len(cur_ids)}


def _idx_by_id(rows, key_names=("id", "id32")):
    out = {}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        for k in key_names:
            if r.get(k) is not None:
                out[r[k]] = r
                break
    return out


def diff_gwe(prev_rows, cur_rows):
    """GWE 效果定义表 diff（按 `id`）：新增/消失/字段变化。"""
    prev, cur = _idx_by_id(prev_rows), _idx_by_id(cur_rows)
    added = [annotate_effect(k) for k in sorted(cur) if k not in prev]
    removed = [annotate_effect(k) for k in sorted(prev) if k not in cur]
    changed = []
    for k in sorted(cur):
        if k not in prev or prev[k] == cur[k]:
            continue
        a, b = prev[k], cur[k]
        fields = {f: {"from": a.get(f), "to": b.get(f)}
                  for f in sorted(set(a) | set(b)) if a.get(f) != b.get(f)}
        changed.append({"id": k, "fields": fields})
    return {"added": added, "removed": removed, "changed": changed,
            "prev_rows": len(prev), "cur_rows": len(cur)}


def diff_config(prev_doc, cur_doc):
    """GameClient 配置 diff：list section 按 id32、其余整体比对。"""
    prev_doc = prev_doc or {}
    cur_doc = cur_doc or {}
    sections = []
    for name in sorted(set(prev_doc) | set(cur_doc)):
        a, b = prev_doc.get(name), cur_doc.get(name)
        if a == b:
            continue
        item = {"section": name}
        if isinstance(a, list) and isinstance(b, list):
            ia, ib = _idx_by_id(a), _idx_by_id(b)
            added = [ib[k] for k in sorted(ib) if k not in ia]
            removed = [ia[k] for k in sorted(ia) if k not in ib]
            changed = []
            for k in sorted(set(ia) & set(ib)):
                if ia[k] != ib[k]:
                    changed.append({"id": k,
                                    "from": ia[k], "to": ib[k]})
            item["counts"] = {"prev": len(a), "cur": len(b), "added": len(added),
                              "removed": len(removed), "changed": len(changed)}
            item["added"] = added[:MAX_REPORT_ROWS]
            item["removed"] = removed[:MAX_REPORT_ROWS]
            item["changed"] = changed[:MAX_REPORT_ROWS]
        else:
            item["counts"] = {"prev": 1, "cur": 1, "added": 0, "removed": 0, "changed": 1}
            item["opaque"] = True
        sections.append(item)
    return {"sections": sections}


def _trim(seq):
    return list(seq[:MAX_REPORT_ROWS]), len(seq)


# --------------------------------------------------------------------------- #
# 落盘：基线 + diff
# --------------------------------------------------------------------------- #
def _baseline(kind):
    if _cache[kind] is None:
        b = _read_json(_p(WATCHES[kind][1]), None)
        _cache[kind] = b if isinstance(b, dict) else False   # False = 确认没有基线
    return _cache[kind] or None


def _save_baseline(kind, obj):
    _write_json(WATCHES[kind][1], obj, indent=None)
    _cache[kind] = obj


def _write_diff(kind, rep):
    _write_json(WATCHES[kind][2], rep)


def _first_rep(kind, sha16, **extra):
    rep = {"kind": kind, "source": "runtime", "at": _now(), "sha16": sha16,
           "prev_sha16": None, "first_capture": True}
    rep.update(extra)
    return rep


def record_items(rows):
    """记录一次 `/api/Progression/items` 目录；内容变了才落 diff。返回 report 或 None。"""
    if not isinstance(rows, list) or not rows:
        return None
    sha16 = _canon(rows)[:16]
    with _lock:
        base = _baseline("items")
        if base and base.get("sha16") == sha16:
            return None
        first = base is None
        prev_rows = (base or {}).get("rows") or []
        diff = diff_items(prev_rows, rows)
        if first:                     # 首次只建基线：不把全部行报成「新增」
            rep = _first_rep("items", sha16,
                             counts={"added": 0, "removed": 0, "changed": 0,
                                     "rows": len(rows), "prev_rows": 0},
                             added=[], removed=[], changed=[])
        else:
            added, n_added = _trim(diff["added"])
            removed, n_removed = _trim(diff["removed"])
            changed, n_changed = _trim(diff["changed"])
            rep = {"kind": "items", "source": "runtime", "at": _now(), "sha16": sha16,
                   "prev_sha16": base.get("sha16"), "first_capture": False,
                   "added": added, "removed": removed, "changed": changed,
                   "counts": {"added": n_added, "removed": n_removed,
                              "changed": n_changed, "rows": len(rows),
                              "prev_rows": diff["prev_rows"]}}
        _write_diff("items", rep)
        _save_baseline("items", {"sha16": sha16, "at": rep["at"],
                                 "count": len(rows), "rows": rows})
        if first:
            log("CONTENT-WATCH items 首次抓取：目录基线已建（%d 行，sha=%s）"
                % (len(rows), sha16[:8]), audit=True)
        else:
            _append_log(rep)
            c = rep["counts"]
            if c["added"] or c["removed"] or c["changed"]:
                log("CONTENT-WATCH items 目录变化: +%d / -%d / ~%d（%d → %d 行，sha=%s）"
                    % (c["added"], c["removed"], c["changed"], diff["prev_rows"],
                       len(rows), sha16[:8]), audit=True)
        return rep


def record_status(status_doc):
    """记录一次 Status 的星球效果；效果集合变了才落 diff。"""
    emap = effect_map(status_doc)
    if not emap:
        return None
    sha16 = _canon(emap)[:16]
    with _lock:
        base = _baseline("status")
        if base and base.get("sha16") == sha16:
            return None
        first = base is None
        # 基线从盘读回时键是字符串（JSON 限制），必须先规整，否则全星误报为"新星"
        diff = diff_effects(_normalize_emap((base or {}).get("effects")), emap)
        cur_ids = sorted({i for v in emap.values() for i in v})
        if first:
            rep = _first_rep("status", sha16,
                             counts={"added": 0, "removed": 0, "new_planets": 0,
                                     "planets": diff["cur_planets"],
                                     "effect_ids": len(cur_ids),
                                     "prev_effect_ids": 0},
                             added_ids=[], removed_ids=[], new_planets=[],
                             planet_changes=[], warId=status_doc.get("warId"),
                             status_time=status_doc.get("time"))
        else:
            rep = {"kind": "status", "source": "runtime", "at": _now(), "sha16": sha16,
                   "prev_sha16": base.get("sha16"), "first_capture": False,
                   "warId": status_doc.get("warId"),
                   "status_time": status_doc.get("time"),
                   "added_ids": [annotate_effect(i) for i in diff["added_ids"]],
                   "removed_ids": diff["removed_ids"],
                   "new_planets": diff["new_planets"],
                   "planet_changes": diff["planet_changes"],
                   "counts": {"added": len(diff["added_ids"]),
                              "removed": len(diff["removed_ids"]),
                              "new_planets": len(diff["new_planets"]),
                              "planets": diff["cur_planets"],
                              "effect_ids": len(cur_ids),
                              "prev_effect_ids": diff["prev_ids"]}}
        _write_diff("status", rep)
        _save_baseline("status", {"sha16": sha16, "at": rep["at"],
                                  "warId": status_doc.get("warId"),
                                  "status_time": status_doc.get("time"),
                                  "effects": emap})
        if first:
            log("CONTENT-WATCH status 首次抓取：星球效果基线已建"
                "（%d 颗星 / %d 个 effect id）"
                % (diff["cur_planets"], diff["cur_ids"]), audit=True)
        else:
            _append_log(rep)
            c = rep["counts"]
            if c["added"] or c["removed"] or c["new_planets"]:
                log("CONTENT-WATCH status 星球效果变化: +%d / -%d 个 id，新星 %d 颗"
                    % (c["added"], c["removed"], c["new_planets"]), audit=True)
        return rep


def record_gwe(rows):
    """记录一次 GWE 效果定义表；表变了才落 diff。"""
    if not isinstance(rows, list) or not rows:
        return None
    sha16 = _canon(rows)[:16]
    with _lock:
        base = _baseline("gwe")
        if base and base.get("sha16") == sha16:
            return None
        first = base is None
        diff = diff_gwe((base or {}).get("rows") or [], rows)
        cur_ids = sorted(_idx_by_id(rows))
        if first:
            rep = _first_rep("gwe", sha16,
                             counts={"added": 0, "removed": 0, "changed": 0,
                                     "rows": len(rows)},
                             added=[], removed=[], changed=[],
                             unknown_offline=unknown_effect_ids(cur_ids))
        else:
            added, n_added = _trim(diff["added"])
            removed, n_removed = _trim(diff["removed"])
            changed, n_changed = _trim(diff["changed"])
            rep = {"kind": "gwe", "source": "runtime", "at": _now(), "sha16": sha16,
                   "prev_sha16": base.get("sha16"), "first_capture": False,
                   "added": added, "removed": removed, "changed": changed,
                   "counts": {"added": n_added, "removed": n_removed,
                              "changed": n_changed, "rows": len(rows),
                              "prev_rows": diff["prev_rows"]},
                   "unknown_offline": unknown_effect_ids(cur_ids)}
        _write_diff("gwe", rep)
        _save_baseline("gwe", {"sha16": sha16, "at": rep["at"], "count": len(rows),
                               "rows": rows})
        if first:
            log("CONTENT-WATCH gwe 首次抓取：效果定义表基线已建（%d 条，%d 条离线表未收录）"
                % (len(rows), len(rep["unknown_offline"])), audit=True)
        else:
            _append_log(rep)
            c = rep["counts"]
            if c["added"] or c["removed"] or c["changed"]:
                log("CONTENT-WATCH gwe 效果表变化: +%d / -%d / ~%d（%d 条）"
                    % (c["added"], c["removed"], c["changed"], len(rows)), audit=True)
        return rep


def record_config(doc):
    """记录一次 `Configuration/GameClient`；配置变了才落 diff。"""
    if not isinstance(doc, dict) or not doc:
        return None
    sha16 = _canon(doc)[:16]
    with _lock:
        base = _baseline("config")
        if base and base.get("sha16") == sha16:
            return None
        first = base is None
        prev_doc = (base or {}).get("doc") or {}
        diff = diff_config(prev_doc, doc) if not first else {"sections": []}
        counts = {"sections": len(doc)}
        for s in diff["sections"]:
            counts["added"] = counts.get("added", 0) + (s.get("counts") or {}).get("added", 0)
            counts["removed"] = counts.get("removed", 0) + (s.get("counts") or {}).get("removed", 0)
            counts["changed"] = counts.get("changed", 0) + (s.get("counts") or {}).get("changed", 0)
        rep = {"kind": "config", "source": "runtime", "at": _now(), "sha16": sha16,
               "prev_sha16": (base or {}).get("sha16"), "first_capture": first,
               "sections": diff["sections"], "counts": counts}
        _write_diff("config", rep)
        _save_baseline("config", {"sha16": sha16, "at": rep["at"], "doc": doc})
        if first:
            log("CONTENT-WATCH config 首次抓取：服务端配置基线已建（%d 个 section）"
                % len(doc), audit=True)
        else:
            _append_log(rep)
            if diff["sections"]:
                log("CONTENT-WATCH config 服务端配置变化: %d 个 section"
                    "（+%d / -%d / ~%d 条）"
                    % (len(diff["sections"]), counts.get("added", 0),
                       counts.get("removed", 0), counts.get("changed", 0)), audit=True)
        return rep


def observe_response(path, body, headers=None):
    """引擎响应旁路入口（拿到的是**服务端原始 body**，改写前）。**绝不抛异常**。"""
    try:
        if not body:
            return None
        if paths.ITEMS_PATH in path:
            plain, _ = httpio.maybe_gunzip(body, headers or {})
            return record_items(json.loads(plain))
        if paths.ALLOWED_PATH in path:
            plain, _ = httpio.maybe_gunzip(body, headers or {})
            return record_status(json.loads(plain))
        if paths.GWE_PATH in path:
            plain, _ = httpio.maybe_gunzip(body, headers or {})
            return record_gwe(json.loads(plain))
        if paths.GAMECLIENT_PATH in path:
            plain, _ = httpio.maybe_gunzip(body, headers or {})
            return record_config(json.loads(plain))
    except Exception as e:                     # noqa: BLE001 - 观测失败不能影响转发
        log_throttled("content-watch", "CONTENT-WATCH 观测失败（已跳过）：%r" % e, every=600)
    return None


# --------------------------------------------------------------------------- #
# 免游戏直拉（四个端点都是公共只读；SeasonPass 之类要登录态的不在此列）
# --------------------------------------------------------------------------- #
def watch_live(timeout=20.0, host=None):
    """免登录直拉四路数据并落基线/diff。返回 `{"at", "results", "errors"}`。"""
    from . import live as live_mod

    host = host or live_mod.DEFAULT_HOST
    out = {"at": _now(), "host": host, "results": {}, "errors": {}}
    recorders = {"items": record_items, "status": record_status,
                 "gwe": record_gwe, "config": record_config}
    for kind, (path, _b, _d) in WATCHES.items():
        try:
            doc = live_mod.https_get(host, path, timeout=timeout)
        except Exception as e:                 # noqa: BLE001 - 单路失败不影响其它路
            out["errors"][kind] = str(e)[:300]
            continue
        try:
            out["results"][kind] = recorders[kind](doc)
        except Exception as e:                 # noqa: BLE001
            out["errors"][kind] = "落盘失败：%r" % (e,)
    return out


# --------------------------------------------------------------------------- #
# 离线复算（老引擎落盘的文件同样能用）
# --------------------------------------------------------------------------- #
def diff_item_files(old_path, new_path):
    """直接比两份已解析的 items 目录 JSON（旧 → 新）。"""
    old = _read_json(old_path, None)
    new = _read_json(new_path, None)
    if not isinstance(old, list) or not isinstance(new, list):
        return {"error": "两份文件都必须是解析后的 items 目录（JSON list）",
                "old": str(old_path), "new": str(new_path)}
    diff = diff_items(old, new)
    added, n_added = _trim(diff["added"])
    removed, n_removed = _trim(diff["removed"])
    changed, n_changed = _trim(diff["changed"])
    rep = {"kind": "items", "source": "offline-diff", "at": _now(),
           "old": str(old_path), "new": str(new_path),
           "added": added, "removed": removed, "changed": changed,
           "counts": {"added": n_added, "removed": n_removed, "changed": n_changed,
                      "rows": diff["cur_rows"], "prev_rows": diff["prev_rows"]}}
    return {"dir": str(paths.CONTENT_WATCH_DIR),
            "items": {"baseline": None, "last_diff": rep},
            "status": {"baseline": None, "last_diff": None, "unknown_effects": []},
            "gwe": {"baseline": None, "last_diff": None},
            "config": {"baseline": None, "last_diff": None}}


def scan_catalog_dumps():
    """扫 `runtime/items_catalog/`，取时间上最近两代快照做 diff（不依赖引擎）。"""
    d = paths.ITEMS_CATALOG_DIR
    try:
        files = sorted(p for p in d.glob("items_*.json"))
    except Exception:
        files = []
    if len(files) < 2:
        return {"error": "运行时目录里不足两份快照，无法对比",
                "dir": str(d), "found": len(files)}
    return diff_item_files(files[-2], files[-1])


# --------------------------------------------------------------------------- #
# 报告
# --------------------------------------------------------------------------- #
def _items_baseline_view(base):
    if not isinstance(base, dict):
        return None
    return {"at": base.get("at"), "sha16": base.get("sha16"), "count": base.get("count")}


def _status_baseline_view(base):
    if not isinstance(base, dict):
        return None
    emap = base.get("effects") or {}
    ids = sorted({i for v in emap.values() for i in v})
    return {"at": base.get("at"), "sha16": base.get("sha16"),
            "warId": base.get("warId"), "status_time": base.get("status_time"),
            "planets": len(emap), "effect_ids": len(ids),
            "unknown_effects": unknown_effect_ids(ids)}


def _gwe_baseline_view(base):
    if not isinstance(base, dict):
        return None
    ids = sorted(_idx_by_id(base.get("rows") or []))
    return {"at": base.get("at"), "sha16": base.get("sha16"), "count": len(ids),
            "unknown_offline": unknown_effect_ids(ids)}


def _config_baseline_view(base):
    if not isinstance(base, dict):
        return None
    doc = base.get("doc") or {}
    return {"at": base.get("at"), "sha16": base.get("sha16"),
            "sections": {k: (len(v) if isinstance(v, list) else "object")
                         for k, v in sorted(doc.items())}}


def report():
    """读运行期落盘的基线与最近 diff（不发请求、不依赖引擎进程）。"""
    status_base = _read_json(_p(WATCHES["status"][1]), None)
    return {
        "dir": str(paths.CONTENT_WATCH_DIR),
        "items": {"baseline": _items_baseline_view(
                      _read_json(_p(WATCHES["items"][1]), None)),
                  "last_diff": _read_json(_p(WATCHES["items"][2]), None)},
        "status": {"baseline": _status_baseline_view(status_base),
                   "last_diff": _read_json(_p(WATCHES["status"][2]), None),
                   "unknown_effects": (unknown_effect_ids(
                       sorted({i for v in ((status_base or {}).get("effects") or {}).values()
                               for i in v})) if isinstance(status_base, dict) else [])},
        "gwe": {"baseline": _gwe_baseline_view(_read_json(_p(WATCHES["gwe"][1]), None)),
                "last_diff": _read_json(_p(WATCHES["gwe"][2]), None)},
        "config": {"baseline": _config_baseline_view(
                       _read_json(_p(WATCHES["config"][1]), None)),
                   "last_diff": _read_json(_p(WATCHES["config"][2]), None)},
    }


def _fmt_item(it):
    cat = it.get("category_label") or ("cat%s" % it.get("progressionCategory"))
    name = it.get("name") or "离线目录无（名字待研究线补）"
    extra = "  parent=%s" % it.get("parentId") if it.get("parentId") is not None else ""
    return ("  itemId=%s  mixId=%s  类别=%s%s  %s"
            % (it.get("itemId"), it.get("mixId"), cat, extra, name))


def _fmt_effect(e):
    name = e.get("name") or "离线表未收录（可能是新效果，名字待补）"
    return "  id=%s  %s" % (e.get("id"), name)


def _fmt_config_row(row):
    keys = ("id32", "mixId", "parentMixId", "enabled", "data", "dataType",
            "probability", "peerSync")
    return "  " + "  ".join("%s=%r" % (k, row.get(k)) for k in keys if k in row)


def format_report(rep, limit=40):
    """把 report()/scan/live 的结果排成人读的文本（CLI 用；返回 str）。"""
    if not isinstance(rep, dict):
        return "没有可显示的侦察结果"
    if rep.get("error"):
        return "无法生成报告：%s" % rep["error"]
    out = ["新 build 内容侦察（只读）"]
    if rep.get("dir"):
        out.append("  数据目录：%s" % rep["dir"])

    # ---- 物品 ----
    it = rep.get("items") or {}
    out.append("")
    out.append("■ 物品目录（/api/Progression/items）")
    base = it.get("baseline")
    if base:
        out.append("  基线：%s  sha=%s  %s 行"
                   % (base.get("at"), (base.get("sha16") or "")[:8], base.get("count")))
    d = it.get("last_diff")
    if not d:
        out.append("  还没有基线 —— 跑一次 `content-watch --live`，或让引擎抓到一次目录")
    elif d.get("first_capture"):
        out.append("  首次抓取：已建基线（%d 行），之后的目录变化会在这里列出"
                   % ((d.get("counts") or {}).get("rows") or 0))
    else:
        c = d.get("counts") or {}
        out.append("  最近变化：%s  +%d / -%d / ~%d 行（%s → %s 行）"
                   % (d.get("at"), c.get("added", 0), c.get("removed", 0),
                      c.get("changed", 0), c.get("prev_rows"), c.get("rows")))
        if c.get("added"):
            out.append("    新增：")
            for x in (d.get("added") or [])[:limit]:
                out.append(_fmt_item(x))
        if c.get("removed"):
            out.append("    消失：")
            for x in (d.get("removed") or [])[:limit]:
                out.append(_fmt_item(x))
        if c.get("changed"):
            out.append("    字段变化：")
            for x in (d.get("changed") or [])[:limit]:
                out.append("  mixId=%s itemId=%s  %s"
                           % (x.get("mixId"), x.get("itemId"),
                              ", ".join("%s: %s → %s" % (f, v.get("from"), v.get("to"))
                                        for f, v in (x.get("fields") or {}).items())))
        if not (c.get("added") or c.get("removed") or c.get("changed")):
            out.append("    （基线建立后目录没有变化）")

    # ---- 星球效果 ----
    st = rep.get("status") or {}
    out.append("")
    out.append("■ 星球效果（Status.planetActiveEffects）")
    sb = st.get("baseline")
    if sb:
        out.append("  基线：%s  warId=%s  status_time=%s  %s 颗星 / %s 个 effect id"
                   % (sb.get("at"), sb.get("warId"), sb.get("status_time"),
                      sb.get("planets"), sb.get("effect_ids")))
    sd = st.get("last_diff")
    if not sd:
        out.append("  基线已建，暂无变化记录" if sb else "  还没有基线")
    elif sd.get("first_capture"):
        out.append("  首次抓取：已建基线（%s 颗星 / %s 个 effect id）"
                   % ((sd.get("counts") or {}).get("planets"),
                      (sd.get("counts") or {}).get("effect_ids")))
    else:
        c = sd.get("counts") or {}
        out.append("  最近变化：%s  +%d / -%d 个 id，新星 %d 颗"
                   % (sd.get("at"), c.get("added", 0), c.get("removed", 0),
                      c.get("new_planets", 0)))
        if c.get("added"):
            out.append("    新增 effect id：")
            for x in (sd.get("added_ids") or [])[:limit]:
                out.append(_fmt_effect(x))
        if c.get("new_planets"):
            out.append("    新出现的星球：%s" % ", ".join(str(i) for i in sd["new_planets"]))
        if not (c.get("added") or c.get("removed") or c.get("new_planets")):
            out.append("    （基线建立后星球效果没有变化）")

    # ---- GWE 效果表 ----
    gw = rep.get("gwe") or {}
    out.append("")
    out.append("■ 效果定义表（GalacticWarEffects，比离线 effects.json 权威）")
    gb = gw.get("baseline")
    if gb:
        out.append("  基线：%s  %s 条（离线表未收录 %d 条）"
                   % (gb.get("at"), gb.get("count"), len(gb.get("unknown_offline") or [])))
    gd = gw.get("last_diff")
    if not gd:
        out.append("  基线已建，暂无变化记录" if gb else "  还没有基线")
    elif gd.get("first_capture"):
        out.append("  首次抓取：已建基线（%s 条）"
                   % ((gd.get("counts") or {}).get("rows")))
    else:
        c = gd.get("counts") or {}
        out.append("  最近变化：%s  +%d / -%d / ~%d（%s 条）"
                   % (gd.get("at"), c.get("added", 0), c.get("removed", 0),
                      c.get("changed", 0), c.get("rows")))
        if c.get("added"):
            out.append("    新增效果定义：")
            for x in (gd.get("added") or [])[:limit]:
                out.append(_fmt_effect(x))
        for x in (gd.get("changed") or [])[:limit]:
            out.append("  id=%s  %s"
                       % (x.get("id"),
                          ", ".join("%s: %s → %s" % (f, v.get("from"), v.get("to"))
                                    for f, v in (x.get("fields") or {}).items())))
        if not (c.get("added") or c.get("removed") or c.get("changed")):
            out.append("    （基线建立后效果表没有变化）")

    # ---- 服务端配置 ----
    cf = rep.get("config") or {}
    out.append("")
    out.append("■ 服务端配置（Configuration/GameClient 的特性开关）")
    cb = cf.get("baseline")
    if cb:
        out.append("  基线：%s  %s" % (cb.get("at"), cb.get("sections")))
    cd = cf.get("last_diff")
    if not cd:
        out.append("  基线已建，暂无变化记录" if cb else "  还没有基线")
    elif cd.get("first_capture"):
        out.append("  首次抓取：已建基线")
    elif cd.get("sections"):
        c = cd.get("counts") or {}
        out.append("  最近变化：%s  %d 个 section（+%d / -%d / ~%d 条）"
                   % (cd.get("at"), len(cd["sections"]), c.get("added", 0),
                      c.get("removed", 0), c.get("changed", 0)))
        for s in cd["sections"]:
            sc = s.get("counts") or {}
            out.append("  [%s] %s → %s 条（+%d / -%d / ~%d）"
                       % (s.get("section"), sc.get("prev"), sc.get("cur"),
                          sc.get("added", 0), sc.get("removed", 0), sc.get("changed", 0)))
            for row in (s.get("added") or [])[:limit]:
                out.append("    新增" + _fmt_config_row(row))
            for row in (s.get("removed") or [])[:limit]:
                out.append("    消失" + _fmt_config_row(row))
    else:
        out.append("  （基线建立后服务端配置没有变化）")

    # ---- 离线表缺口 ----
    unk = st.get("unknown_effects") or []
    if unk:
        out.append("")
        out.append("■ 离线 effects.json 未收录、但线上存在的 effect id（%d 个）" % len(unk))
        for e in unk[:limit]:
            out.append(_fmt_effect(e))

    out.append("")
    out.append("口径：新增行 / 新增 id 是**观测**，不等于「新内容已确认」；名字要研究线重跑"
               "（物品名 LoadoutEntry/dlbin，效果名 effects CSV）才能补上。")
    return "\n".join(out)
