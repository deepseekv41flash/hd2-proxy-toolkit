#!/usr/bin/env python3
r"""换包后只读自动验收（对齐协调线认可的 3 项绿色自检）。

    python tools/verify_after_swap.py                        # 按默认期望版本 0.12.0-alpha.3 验
    python tools/verify_after_swap.py --expect-version 0.11.0-alpha.3   # 换包前先跑一次当基线
    python tools/verify_after_swap.py --exe D:\...\hd2proxy.exe --state-dir C:\Users\..\HD2ProxyStudio

只读：只读 exe 版本、控制面 HTTP、日志文件、落盘目录、证书；不写任何文件、不重启进程。

预期结果：
  * 换包**前**（旧包 0.11.0-alpha.3）跑 → 1/2/3/5a 应 FAIL（旧包没有审计两行、没有运行时目录落盘）；
  * 换包**后**并重启引擎 → 应全 PASS；5b 在"还没进过军械库"时是 WARN，进一次后应转 PASS。
退出码：0 = 无 FAIL（可有 WARN）；1 = 有 FAIL。
"""

import argparse
import glob
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# 默认不写死任何本机路径：优先环境变量，其次要求显式 --exe（见 main 里的校验）。
DEFAULT_EXE = os.environ.get("HD2PROXY_EXE", "")
DEFAULT_STATE = Path(os.environ.get("LOCALAPPDATA", "")) / "HD2ProxyStudio"

RESULTS = []


def record(name, status, detail=""):
    RESULTS.append((name, status, detail))
    print("[%s] %-28s %s" % (status, name, detail))


def http_json(url, timeout=3.0):
    req = urllib.request.Request(url, headers={"Cache-Control": "no-store"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def main(argv=None):
    ap = argparse.ArgumentParser(description="换包后只读自动验收")
    ap.add_argument("--exe", default=DEFAULT_EXE,
                    help="换包后的 hd2proxy.exe 路径（也可用环境变量 HD2PROXY_EXE）")
    ap.add_argument("--expect-version", default="",
                    help="期望版本；留空则只打印不比对")
    ap.add_argument("--state-dir", default=str(DEFAULT_STATE))
    ap.add_argument("--port", type=int, default=17897)
    a = ap.parse_args(argv)
    state = Path(a.state_dir)

    if not a.exe:
        print("缺少 --exe：请给出 hd2proxy.exe 的路径，或设置环境变量 HD2PROXY_EXE。")
        print("  例：python tools/verify_after_swap.py --exe <换包目录>/hd2proxy/hd2proxy.exe")
        return 2

    # ---- 1) 包版本 ----
    try:
        out = subprocess.run([a.exe, "--version"], capture_output=True, text=True,
                             timeout=60).stdout.strip().splitlines()
        ver = out[0].strip() if out else ""
    except Exception as e:                      # noqa: BLE001
        ver = ""
        record("1-包版本", "FAIL", "运行 %s 失败：%r" % (a.exe, e))
    if ver:
        if not a.expect_version:
            record("1-包版本", "PASS", "%s（未指定期望版本，仅打印）" % ver)
        else:
            record("1-包版本", "PASS" if ver == a.expect_version else "FAIL",
                   "%s（期望 %s）" % (ver, a.expect_version))

    # ---- 2) 进程 / 控制面 ----
    engine_json = {}
    try:
        engine_json = json.loads((state / "engine.json").read_text(encoding="utf-8"))
    except Exception:                           # noqa: BLE001
        record("2-控制面", "FAIL", "读不到 engine.json（引擎没起？）")
    if engine_json:
        tok = engine_json.get("token", "")
        base = "http://127.0.0.1:%d" % a.port
        try:
            health = http_json("%s/health?token=%s" % (base, tok))
            status = http_json("%s/status?token=%s" % (base, tok))
            cfg = http_json("%s/config?token=%s" % (base, tok))
            run_ver = status.get("version", "")
            ok = bool(health.get("ok")) and cfg.get("mode") == "profile"
            detail = "health.ok=%s 运行版本=%s profile=%s" % (
                health.get("ok"), run_ver, cfg.get("name"))
            if ok and run_ver and run_ver != a.expect_version:
                detail += " ← 运行版本与期望不符（可能还没重启引擎）"
                ok = False
            record("2-控制面", "PASS" if ok else "FAIL", detail)
        except Exception as e:                  # noqa: BLE001
            record("2-控制面", "FAIL", "控制面请求失败：%r" % e)

    # ---- 3) 启动审计两行 ----
    logp = state / "logs" / "proxy.log"
    lines = []
    try:
        lines = logp.read_text(encoding="utf-8", errors="replace").splitlines()[-8000:]
    except Exception as e:                      # noqa: BLE001
        record("3-启动审计", "FAIL", "读不到 proxy.log：%r" % e)
    if lines:
        # 启动横幅（hd2proxy engine ... listen=）是**分界**而不是起点：
        # 两条审计行打在它**之前**，UNLOCK 各行打在它**之后**。
        # 起点必须取"上一次 engine 退出" —— 用 banner-20 会把**上一局尾部**算进来（实测踩过：
        # 新启动块只有 10 行时，上一局的 +55 那几行落进窗口 ⇒ unlock 五项假阳性）。
        banner = 0
        for i, ln in enumerate(lines):
            if "hd2proxy engine" in ln and "listen=" in ln:
                banner = i
        start = max(0, banner - 20)
        for i in range(banner, -1, -1):
            if "engine 退出" in lines[i] or "engine 启动" in lines[i]:
                start = i
                break
        boot = lines[start:]
        has_side = any("改装显示改写（响应侧）" in ln for ln in boot)
        has_put = any("改装写入（请求侧 PUT）" in ln for ln in boot)
        record("3-启动审计", "PASS" if (has_side and has_put) else "FAIL",
               "侧=%s PUT=%s（本次启动块 %d 行）" % (has_side, has_put, len(boot)))

        # ---- 4) 一键解锁五连 ----
        marks = [("运行期目录已缓存", "运行期目录缓存"),
                 ("inventory.customization", "改装条目(库存)"),
                 ("INV REWRITE", "库存改写行"),
                 ("按运行期目录里带附件的武器展开", "改装条目(改装响应)"),
                 ("战团条目已缓存", "战团名单缓存")]
        miss = [label for key, label in marks if not any(key in ln for ln in boot)]
        record("4-一键解锁五连", "PASS" if not miss else "FAIL",
               "缺：%s" % (", ".join(miss) if miss else "无"))

    # ---- 5) 新能力落盘 ----
    started = engine_json.get("started_at", "")
    try:
        t0 = datetime.fromisoformat(started) if started else None
    except ValueError:
        t0 = None
    item_files = sorted(glob.glob(str(state / "runtime" / "items_catalog" / "items_*.json")))
    if not item_files:
        record("5a-运行时目录落盘", "FAIL",
               "没有 runtime/items_catalog/items_*.json（旧包不会写；新包首次拉 items 后才有）")
    else:
        try:
            doc = json.loads(Path(item_files[-1]).read_text(encoding="utf-8"))
            rows = len(doc) if isinstance(doc, list) else -1
            fresh = (t0 is None) or (
                datetime.fromtimestamp(os.path.getmtime(item_files[-1])) >= t0)
            record("5a-运行时目录落盘", "PASS" if rows > 0 else "FAIL",
                   "%s（%d 行，本次启动后=%s）" % (Path(item_files[-1]).name, rows, fresh))
        except Exception as e:                  # noqa: BLE001
            record("5a-运行时目录落盘", "FAIL", "解析失败：%r" % e)

    dumps = sorted(glob.glob(str(state / "runtime" / "customize_dump" / "customize_*.json")),
                   key=os.path.getmtime)
    if not dumps:
        record("5b-改装响应体落盘", "WARN", "没有 customize_dump（进一次军械库才有；不算失败）")
    else:
        fresh = (t0 is None) or (datetime.fromtimestamp(os.path.getmtime(dumps[-1])) >= t0)
        record("5b-改装响应体落盘", "PASS" if fresh else "WARN",
               "%s（本次启动后=%s）" % (Path(dumps[-1]).name, fresh))

    # ---- 6) 证书 ----
    try:
        sess = json.loads((state / "certs" / "session.json").read_text(encoding="utf-8"))
        na = datetime.fromisoformat(sess["not_after"])
        left = (na - datetime.now(timezone.utc)).total_seconds() / 3600.0
        record("6-证书", "PASS" if left > 0 else "FAIL",
               "notAfter=%s（剩 %.1f h）" % (sess["not_after"], left))
    except Exception as e:                      # noqa: BLE001
        record("6-证书", "FAIL", "读不到 session.json：%r" % e)

    fails = [r for r in RESULTS if r[1] == "FAIL"]
    warns = [r for r in RESULTS if r[1] == "WARN"]
    print()
    print("== 汇总：PASS %d / WARN %d / FAIL %d ==" % (
        len(RESULTS) - len(fails) - len(warns), len(warns), len(fails)))
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
