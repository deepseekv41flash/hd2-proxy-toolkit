#!/usr/bin/env python3
"""提交前自查：仓库里不得出现「禁止词」。

设计：**词表不入库**。词表来源（按优先级）：
  1. 环境变量 `HD2_FORBIDDEN`（用逗号分隔）
  2. 本地未跟踪文件 `.git/info/forbidden.txt`（每行一个词）
  3. 命令行附加词 `--extra 词A,词B`

这样公开仓里只留"检查器"，不留"被禁的具体值"。

用法（提交前跑一次）：
    python tools/check_forbidden.py            # 有命中则退出码 1
    python tools/check_forbidden.py --verbose
"""

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", "build", "dist", "__pycache__", ".venv", "node_modules", ".pytest_cache"}
SKIP_EXT = {".pyc", ".pyo", ".zip", ".exe", ".dll", ".pyd", ".png", ".jpg", ".jpeg",
            ".webp", ".gif", ".ico", ".whl", ".gz", ".zst"}


def load_words(extra=""):
    words = []
    env = os.environ.get("HD2_FORBIDDEN", "")
    if env:
        words += [w.strip() for w in env.split(",") if w.strip()]
    local = Path(ROOT, ".git", "info", "forbidden.txt")
    if local.is_file():
        words += [ln.strip() for ln in local.read_text(encoding="utf-8").splitlines()
                  if ln.strip() and not ln.strip().startswith("#")]
    if extra:
        words += [w.strip() for w in extra.split(",") if w.strip()]
    seen, out = set(), []
    for w in words:
        if w.lower() not in seen:
            seen.add(w.lower())
            out.append(w)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="提交前禁止词自查")
    ap.add_argument("--extra", default="", help="附加词，逗号分隔（只用于本次检查）")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args(argv)

    words = load_words(a.extra)
    if not words:
        print("!! 没有词表：请设置 HD2_FORBIDDEN 或写 .git/info/forbidden.txt；本次不检查")
        return 2
    if a.verbose:
        print("词表：%d 个（来源：HD2_FORBIDDEN / .git/info/forbidden.txt / --extra）" % len(words))

    lowered = [(w, w.lower()) for w in words]
    hits = []
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.suffix.lower() in SKIP_EXT:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore").lower()
        except OSError:
            continue
        for raw, low in lowered:
            if low in text:
                hits.append((str(path.relative_to(ROOT)), raw))

    if not hits:
        print("OK  未发现禁止词（扫描 %d 个文件）" % sum(
            1 for p in ROOT.rglob("*") if p.is_file()
            and not any(part in SKIP_DIRS for part in p.parts)))
        return 0
    print("!! 发现 %d 处禁止词命中：" % len(hits))
    for rel, w in hits:
        print("   %-60s  <命中>" % rel)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
