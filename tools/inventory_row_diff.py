#!/usr/bin/env python3
"""逐字段对比 `/api/Progression/inventory` 的「注入前 / 注入后」物品行。

用途：判断某把武器在客户端实际收到的 inventory 里是"服务端原始就有"还是"一键解锁补的"，
以及两行在 `items[]` 里到底有哪些字段不同（有没有 amount / owned / unlocked 之类）。

    python tools/inventory_row_diff.py         --raw <inventory_capture.json> --catalog <items_catalog.json> --profile <profile.json>         --mixid 2112173638 --mixid 4101644410

只读：只解析本地文件并调用引擎里的纯函数，不发请求、不写盘。
"""

import argparse
import json
import os
import sys


def main(argv=None):
    ap = argparse.ArgumentParser(description="inventory 注入前/后逐字段对比（只读）")
    ap.add_argument("--raw", required=True, help="注入前的 inventory 响应 JSON")
    ap.add_argument("--catalog", required=True, help="运行时 items 目录 JSON（list）")
    ap.add_argument("--profile", required=True, help="profile JSON（用它的 inventory 配置）")
    ap.add_argument("--mixid", type=int, action="append", required=True)
    args = ap.parse_args(argv)

    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, os.path.join(here, "src"))
    from hd2proxy.engine import config, unlock_all
    from hd2proxy.engine.hooks import inventory

    catalog = json.load(open(args.catalog, "r", encoding="utf-8"))
    unlock_all.set_catalog(catalog)
    raw = open(args.raw, "rb").read()
    profile = config.load_profile_file(args.profile)
    spec = config.to_engine_spec(profile)

    pre = json.loads(raw)
    new_body, added, removed = inventory.inventory_rewrite(raw, spec=spec.inventory)
    post = json.loads(new_body) if new_body else pre

    print("# 注入前 items: %d 行 | 本次补: %d 行 | 注入后: %d 行"
          % (len(pre.get("items") or []), added, len(post.get("items") or [])))
    keys = set()
    for doc in (pre, post):
        for it in doc.get("items") or []:
            if isinstance(it, dict):
                keys.update(it.keys())
    print("# items[] 出现的全部键: %s" % sorted(keys))

    def row(doc, mid):
        return next((i for i in (doc.get("items") or []) if i.get("mixId") == mid), None)

    for mid in args.mixid:
        a, b = row(pre, mid), row(post, mid)
        print()
        print("=== mixId %d ===" % mid)
        print("  注入前（服务端原始）: %s" % json.dumps(a, ensure_ascii=False))
        print("  注入后（客户端收到）: %s" % json.dumps(b, ensure_ascii=False))
        if a is None and b is not None:
            print("  来源: **一键解锁补的**（原始响应里没有这一行）")
        elif a is not None:
            print("  来源: 服务端原始就有（注入前后%s）" % ("完全相同" if a == b else "不同"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
