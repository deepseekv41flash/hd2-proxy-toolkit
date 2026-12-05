#!/usr/bin/env python3
"""逐字段 diff：运行时 `/api/Progression/items` 目录里的若干武器行。

用途：判定"某把武器为什么不能改装"这类问题时，把目标行与**可改装**对照行并排展开，
并在同一 `progressionCategory` 内看该字段的取值分布（判断"这个值是不是异常"）。

    python tools/items_row_diff.py --items <items_*.json> --mixid 2112173638 --mixid 4101644410
    python tools/items_row_diff.py --items <items_*.json> --mixid ... --customize <customize_v2.json>

只读：只解析已有 JSON，不发请求、不改文件。
"""

import argparse
import collections
import json
import sys


def load(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def shape(row):
    """一行记录的"形状"：忽略 id 与具体取值，只留可能当开关的判别位。"""
    return (row.get("isConsumable"), row.get("requiredLevel"), row.get("progressionCategory"),
            bool(row.get("tags")), bool(row.get("requiredItems")),
            bool(row.get("buyPrice")), bool(row.get("sellPrice")),
            row.get("parentId") is not None)


def main(argv=None):
    ap = argparse.ArgumentParser(description="运行时 items 目录逐字段 diff（只读）")
    ap.add_argument("--items", required=True, help="解析后的 items 目录 JSON（list）")
    ap.add_argument("--mixid", type=int, action="append", required=True, help="目标 mixId，可重复")
    ap.add_argument("--customize", default="", help="可选：Customize/v2 响应 JSON，用来标出"
                                                    "「客户端有改装记录」的武器")
    args = ap.parse_args(argv)

    rows = load(args.items)
    if not isinstance(rows, list):
        print("ERROR: --items 必须是 list（items 目录）", file=sys.stderr)
        return 2
    by_mix = {}
    for r in rows:
        if isinstance(r, dict) and r.get("mixId") is not None:
            by_mix[r["mixId"]] = r
    print("# 运行时 items 目录：%d 行" % len(rows))

    editable = set()
    if args.customize:
        doc = load(args.customize)
        items = doc.get("items") if isinstance(doc, dict) else doc
        editable = {c.get("mixId32") for c in (items or []) if isinstance(c, dict)}
        print("# Customize/v2 里有改装记录的武器：%d 把" % len(editable))

    targets = []
    for m in args.mixid:
        r = by_mix.get(m)
        if r is None:
            print("!! mixId %d 不在 items 目录里" % m)
            continue
        targets.append((m, r))
    if not targets:
        return 2

    keys = []
    for _m, r in targets:
        for k in r:
            if k not in keys:
                keys.append(k)

    print()
    print("## 逐字段并排（. = 该行没有这个键）")
    width = max(len(k) for k in keys) + 2
    print("| " + "field".ljust(width) + " | " + " | ".join("mixId %d" % m for m, _ in targets) + " |")
    for k in keys:
        cells = []
        for _m, r in targets:
            cells.append("." if k not in r else json.dumps(r.get(k), ensure_ascii=False))
        print("| " + k.ljust(width) + " | " + " | ".join(cells) + " |")

    if len(targets) > 1:
        common = [k for k in keys if all(k in r for _m, r in targets)]
        diff = [k for k in common if len({json.dumps(r.get(k), sort_keys=True) for _m, r in targets}) > 1]
        print()
        print("## 取值不同的字段（共同键 %d 个）：%s" % (len(common), ", ".join(diff) or "（无）"))

    cat = targets[0][1].get("progressionCategory")
    peers = [r for r in rows if r.get("progressionCategory") == cat]
    print()
    print("## progressionCategory=%r 内取值分布（%d 行）" % (cat, len(peers)))
    for k in keys:
        present = [r for r in peers if k in r]
        vals = collections.Counter(json.dumps(r.get(k), sort_keys=True) for r in present)
        if len(vals) == 1 and len(present) == len(peers):
            print("  %-20s 恒为 %s（%d/%d）" % (k, next(iter(vals)), len(present), len(peers)))
        else:
            top = ", ".join("%s x%d" % (v, n) for v, n in vals.most_common(5))
            print("  %-20s 键存在 %d/%d；取值 %s" % (k, len(present), len(peers), top))

    if editable:
        print()
        print("## 「有改装记录」vs「无改装记录」按行形状交叉（同一 category）")
        buckets = collections.defaultdict(lambda: [0, 0])
        for r in peers:
            slot = buckets[shape(r)]
            slot[0 if r["mixId"] in editable else 1] += 1
        for s, (n_ed, n_no) in sorted(buckets.items(), key=lambda kv: -(kv[1][0] + kv[1][1])):
            print("  可改 %3d | 不可改 %3d | shape=%s" % (n_ed, n_no, s))
        print()
        for m, r in targets:
            s = shape(r)
            n_ed, n_no = buckets.get(s, (0, 0))
            print("  目标 %d 的 shape=%s → 同形状里 可改 %d / 不可改 %d（有改装记录=%s）"
                  % (m, s, n_ed, n_no, m in editable))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
