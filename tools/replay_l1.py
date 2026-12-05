#!/usr/bin/env python3
"""L1/L2/L3 重放取证执行器（**默认 dry-run，--send 才真的发一次**）。

为什么不用 CLI 直接跑：中文 Windows 控制台按 GBK 解码 CLI 的 UTF-8 输出会崩，
上一次 L1 就是这样把**响应体**丢掉的（引擎侧状态码还在，但 resp_head 没了）。
本脚本全程 utf-8 + errors=replace，并把完整结果落盘 JSON。

    python tools/replay_l1.py                    # dry-run：只打印内存里那条请求的摘要
    python tools/replay_l1.py --send             # 真的发一次（会覆盖该武器配装！）
    python tools/replay_l1.py --send --body-file new.json   # L3：只换 body、沿用原 header

只读原则：除 `--send` 外不发任何网络请求；`--send` 每次调用**只发一次**。
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

STATE_DIR = Path(os.environ.get("LOCALAPPDATA", "")) / "HD2ProxyStudio"
DEFAULT_OUT = Path("D:/mod/release-test")


def _ctl(path, method="GET", body=None):
    st = json.loads((STATE_DIR / "engine.json").read_text(encoding="utf-8"))
    base = (st.get("url") or "http://127.0.0.1:17897").rstrip("/")
    token = st.get("token") or ""
    data = None
    headers = {"X-HD2-Token": token}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=90) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raw = e.read()
    return json.loads(raw.decode("utf-8", "replace"))


def main(argv=None):
    ap = argparse.ArgumentParser(description="Customize PUT 重放取证（默认 dry-run）")
    ap.add_argument("--send", action="store_true", help="真的发送（每次只发一次）")
    ap.add_argument("--body-file", default="", help="L3：替换 body（沿用原 header）")
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT))
    a = ap.parse_args(argv)

    summary = _ctl("/replay-customize")
    print("内存中的请求：", json.dumps(summary, ensure_ascii=False))
    payload = {"confirm": bool(a.send)}
    if a.body_file:
        payload["body_override"] = Path(a.body_file).read_text(encoding="utf-8")
        print("L3：将用 body_file 替换 body（header 保持原样）")
    if not a.send:
        res = _ctl("/replay-customize", method="POST", body=payload)
        print("dry-run：", json.dumps(res, ensure_ascii=False))
        print("（没发。确认无误后加 --send，且只会发一次）")
        return 0

    t0 = datetime.now().isoformat(timespec="seconds")
    print("发送中 …（只发一次）")
    res = _ctl("/replay-customize", method="POST", body=payload)
    rec = {"sent_at": t0, "summary_before": summary, "sent_body_file": a.body_file,
           "result": res}
    out_dir = Path(a.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    fp = out_dir / ("replay_%s.json" % time.strftime("%Y%m%dT%H%M%S"))
    fp.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False, indent=1))
    print("结果已落盘：", fp)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
