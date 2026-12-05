#!/usr/bin/env python3
"""拆解 Customize/v2 响应体：哪条是「服务端原始记录」，哪条是引擎的 `inject_customizations` 补的。

用途：回答"某把武器在这份响应里到底有没有条目 / 是不是我们自己补的"。
判据：`unlock_all.inject_customizations()` 补的条目形状固定 ——
`modes: []`、`activeIndex: 0`、`customizations: [{index: 0, slots: [0]*8}]`；
其余条目视为**注入前**的服务端原始记录。

    python tools/customize_body_inspect.py --body runtime/customize_dump/customize_*.json         --mixid 2112173638

只读：只解析传入的 JSON，不改文件、不发请求。
"""

import argparse
import hashlib
import json


def is_injected(entry):
    cs = entry.get("customizations") or []
    return (entry.get("modes") == [] and len(cs) == 1
            and cs[0].get("index") == 0
            and len(cs[0].get("slots") or []) == 8
            and all(v == 0 for v in cs[0]["slots"]))


def main(argv=None):
    ap = argparse.ArgumentParser(description="拆解 Customize/v2 响应体（只读）")
    ap.add_argument("--body", required=True, help="实际发出的响应体 JSON（含 items）")
    ap.add_argument("--mixid", type=int, action="append", default=[], help="要展开的 mixId32")
    args = ap.parse_args(argv)

    raw = open(args.body, "rb").read()
    doc = json.loads(raw)
    items = doc.get("items") or []
    injected = [i for i in items if is_injected(i)]
    pre = [i for i in items if not is_injected(i)]
    print("# body: %s" % args.body)
    print("# size: %d B | sha256: %s" % (len(raw), hashlib.sha256(raw).hexdigest()))
    print("# entries: %d = 注入前 %d + inject_customizations 补的 %d"
          % (len(items), len(pre), len(injected)))
    for m in args.mixid:
        inbody = next((i for i in items if i.get("mixId32") == m), None)
        inpre = next((i for i in pre if i.get("mixId32") == m), None)
        print()
        print("## mixId32 %d" % m)
        print("  注入后（实际发给客户端）: %s" % json.dumps(inbody, ensure_ascii=False))
        print("  注入前（服务端原始记录）: %s" % json.dumps(inpre, ensure_ascii=False))
        print("  是否由 inject_customizations 补的: %s" % (inbody is not None and is_injected(inbody)))
        print("  前后是否一致: %s" % (inbody == inpre))
        if inbody is not None and inpre is not None:
            cs = inbody.get("customizations") or []
            if not cs:
                print("  !! customizations 是空数组 —— 有「条目」但**没有预设**（不是全零槽，是根本没有 slot）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
