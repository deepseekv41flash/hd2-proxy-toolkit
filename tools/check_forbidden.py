#!/usr/bin/env python3
r"""提交前自查（公开仓纪律）。

三类检查（词表**不入库**：HD2_FORBIDDEN / .git/info/forbidden.txt / --extra）：

  A 正查      ：文件里出现禁止词
  B 哈希反查  ：出现 sha256(禁止词)[:8] / [:16]
                —— 小字符集词的 sha8 可被毫秒级暴力反查，效用上等于公布原值
  C 8hex 反查 ：文档面（*.md）出现 8 位 hex token 时必须可解释：
                放行 = 全数字（日期/版本/错误码）/ 纯 0|f 掩码 / 仓库内文件内容 sha8 /
                       tools/hex_allow.txt（每行 `token  # 理由`）

历史模式（发布前建议跑一次）：
  python tools/check_forbidden.py --history     # 扫 git 全历史的每个 blob（只做 A/B）

产物集合模式（回答「已发布资产里有没有」；与解包逐项扫互补：一个证当前，一个证从未）：
  python tools/check_forbidden.py --ship-set <tag>   # 只扫打包输入集：src/ + data/ + 两个入口脚本（A + B）

用法：
  python tools/check_forbidden.py               # 工作区：A + B + C
  python tools/check_forbidden.py --history     # 全历史：A + B
  python tools/check_forbidden.py --ship-set v0.12.1-alpha.1  # 产物输入集：A + B
  python tools/check_forbidden.py --extra a,b   # 临时补词
"""

import argparse
import hashlib
import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", "build", "dist", "__pycache__", ".venv", "node_modules", ".pytest_cache"}
SKIP_EXT = {".pyc", ".pyo", ".zip", ".exe", ".dll", ".pyd", ".png", ".jpg", ".jpeg",
            ".webp", ".gif", ".ico", ".whl", ".gz", ".zst"}
HEX8 = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{8})(?![0-9a-fA-F])")
HISTORY_EXT = {".md", ".py", ".txt", ".yml", ".yaml", ".toml", ".cfg", ".ini",
               ".ps1", ".cmd", ".sh", ".bat", ".json", ""}
HISTORY_MAX_BYTES = 2 * 1024 * 1024   # 历史里的数据目录大文件跳过（只扫文档/代码）
ALLOW_FILE = ROOT / "tools" / "hex_allow.txt"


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


def load_hex_allow():
    allowed = {}
    if ALLOW_FILE.is_file():
        for ln in ALLOW_FILE.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if not ln or ln.startswith("#"):
                continue
            tok = ln.split("#", 1)[0].strip().lower()
            if len(tok) == 8:
                allowed[tok] = ln
    return allowed


def content_sha8_set():
    shas = set()
    for p in ROOT.rglob("*"):
        if not p.is_file() or any(x in SKIP_DIRS for x in p.parts) or p.suffix.lower() in SKIP_EXT:
            continue
        try:
            shas.add(hashlib.sha256(p.read_bytes()).hexdigest()[:8])
        except OSError:
            pass
    return shas


def iter_text_files(root=ROOT):
    for p in root.rglob("*"):
        if not p.is_file() or any(x in SKIP_DIRS for x in p.parts):
            continue
        if p.suffix.lower() in SKIP_EXT:
            continue
        try:
            yield p, p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue


def scan_text(text, words, hash_targets):
    low = text.lower()
    hits = []
    for w in words:
        if w.lower() in low:
            hits.append(("word", w))
    for tok, (kind, word) in hash_targets.items():
        if tok in low:
            hits.append((kind, word))
    return hits


def check_worktree(words, verbose):
    problems = []
    hash_targets = {}
    for w in words:
        b = w.encode()
        hash_targets[hashlib.sha256(b).hexdigest()[:8]] = ("sha8", w)
        hash_targets[hashlib.sha256(b).hexdigest()[:16]] = ("sha16", w)
    n = 0
    for p, text in iter_text_files():
        n += 1
        for kind, val in scan_text(text, words, hash_targets):
            problems.append((str(p.relative_to(ROOT)), kind, val))
    if verbose:
        print("  已扫 %d 个文本文件（A 正查 + B 哈希反查）" % n)
    return problems


def check_hex_surface(verbose):
    allowed = load_hex_allow()
    content = content_sha8_set()
    docs = [p for p in (list(ROOT.glob("*.md")) + list((ROOT / "docs").rglob("*.md"))
                        + list((ROOT / "evidence").rglob("*.md"))) if p.is_file()]
    unknown = []
    for p in docs:
        text = p.read_text(encoding="utf-8", errors="ignore")
        for i, line in enumerate(text.splitlines(), 1):
            for m in HEX8.finditer(line):
                tok = m.group(1).lower()
                if tok.isdigit() or tok in content or tok in allowed:
                    continue
                if (re.fullmatch(r"(0{4,8}|f{4,8})", tok)
                        or tok.startswith("ffff") or tok.startswith("0000")):
                    continue
                unknown.append((str(p.relative_to(ROOT)), i, tok))
    if verbose:
        print("  C：已扫 %d 份文档；白名单 %d 项、内容 sha8 %d 个"
              % (len(docs), len(allowed), len(content)))
    return unknown


def check_history(words, verbose):
    """全历史：对所有 blob 做 A/B（不做 C：历史里数据文件太多，噪音无意义）。

    实现：先 git rev-list 拿唯一 blob，再逐个 `git cat-file blob` 读 —— 逐个子进程比
    `cat-file --batch` 的管道交互简单可靠（后者在本机挂住过）。候选约 1.9k 个，几十秒量级。
    """
    hash_targets = {}
    for w in words:
        b = w.encode()
        hash_targets[hashlib.sha256(b).hexdigest()[:8]] = ("sha8", w)
        hash_targets[hashlib.sha256(b).hexdigest()[:16]] = ("sha16", w)

    out = subprocess.run(["git", "rev-list", "--all", "--objects"], cwd=str(ROOT),
                         capture_output=True, text=True, encoding="utf-8", errors="replace")
    if out.returncode != 0:
        return None, "git rev-list 失败：%s" % (out.stderr or "")[:200]
    blob_path = {}
    for ln in out.stdout.splitlines():
        parts = ln.split(" ", 1)
        if len(parts) == 2 and len(parts[0]) == 40:
            blob_path.setdefault(parts[0], parts[1])
    shas = sorted(s for s, p in blob_path.items() if Path(p).suffix.lower() in HISTORY_EXT)
    if verbose:
        print("  历史候选 blob：%d 个（限 .md/.py/.txt/.yml/.json 等，跳过二进制与超大文件）"
              % len(shas), flush=True)

    hits = []
    for i, sha in enumerate(shas, 1):
        r = subprocess.run(["git", "cat-file", "blob", sha], cwd=str(ROOT), capture_output=True)
        data = r.stdout or b""
        if len(data) > HISTORY_MAX_BYTES:
            continue
        for kind, val in scan_text(data.decode("utf-8", "ignore"), words, hash_targets):
            hits.append((sha, blob_path.get(sha, "?"), kind, val))
        if verbose and i % 500 == 0:
            print("    …已扫 %d/%d" % (i, len(shas)), flush=True)
    return hits, None
SHIP_INPUTS = ["src", "data", "tools/pyinstaller_entry.py",
               "tools/pyinstaller_gui_entry.py"]


def ship_set_files(ref):
    """该 ref 下的打包输入集，由 tools/build_dist.py 的 SPEC/stage_data 定义。

    打包只消费三样：src/（PyInstaller pathex + Analysis）、data/（datas + stage_data）、
    两个入口脚本。docs/ 不在此集合内 —— 这是"产物结构性不可能含某内容"的判据，
    与"解包逐项扫"互补：后者证当前，前者证从未。
    """
    verify = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--verify", "--quiet",
                             ref + "^{commit}"], capture_output=True)
    if verify.returncode != 0:
        return None, "ref 不存在：%s" % ref
    out = subprocess.run(["git", "-C", str(ROOT), "ls-tree", "-r", "--name-only",
                          ref, "--"] + SHIP_INPUTS, capture_output=True)
    if out.returncode != 0:
        return None, "git ls-tree 失败：%s" % ref
    return [ln for ln in out.stdout.decode("utf-8", "ignore").splitlines() if ln.strip()], ""


def check_ship_set(ref, words):
    hash_targets = {}
    for w in words:
        b = w.encode()
        hash_targets[hashlib.sha256(b).hexdigest()[:8]] = ("sha8", w)
        hash_targets[hashlib.sha256(b).hexdigest()[:16]] = ("sha16", w)
    files, err = ship_set_files(ref)
    if err:
        return None, err
    problems, scanned, skipped = [], 0, 0
    for path in files:
        blob = subprocess.run(["git", "-C", str(ROOT), "cat-file", "blob",
                               "%s:%s" % (ref, path)], capture_output=True)
        if blob.returncode != 0 or len(blob.stdout) > HISTORY_MAX_BYTES:
            skipped += 1
            continue
        scanned += 1
        for kind, val in scan_text(blob.stdout.decode("utf-8", "ignore"), words, hash_targets):
            problems.append((path, kind, val))
    return {"ref": ref, "files": files, "scanned": scanned,
            "skipped": skipped, "problems": problems}, ""



def main(argv=None):
    ap = argparse.ArgumentParser(description="提交前自查（A 正查 / B 哈希反查 / C 文档 8hex 反查）")
    ap.add_argument("--ship-set", default="", metavar="REF",
                    help="只扫该 ref 的打包输入集（src/ + data/ + 两个入口脚本），证产物'结构性不含'")
    ap.add_argument("--extra", default="", help="附加词，逗号分隔（只用于本次检查）")
    ap.add_argument("--history", action="store_true", help="扫 git 全历史每个 blob（只做 A/B）")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args(argv)

    words = load_words(a.extra)
    if not words:
        print("!! 没有词表：请设置 HD2_FORBIDDEN 或写 .git/info/forbidden.txt；本次不检查")
        return 2
    if a.verbose:
        print("词表：%d 个（不入库）" % len(words))

    if a.history:
        hits, err = check_history(words, a.verbose)
        if err:
            print("!! " + err)
            return 2
        if not hits:
            print("OK  全历史未发现禁止词及其哈希指纹")
            return 0
        print("!! 全历史发现 %d 处命中（历史不重写；仅用于记录与判断）：" % len(hits))
        for sha, path, kind, val in hits[:40]:
            print("   %s  %-8s  %-46s  (%s)" % (sha[:10], kind, path[:46], val))
        return 1

    if a.ship_set:
        res, err = check_ship_set(a.ship_set, words)
        if err:
            print("!! " + err)
            return 2
        n_src = sum(1 for p in res["files"] if p.startswith("src/"))
        n_data = sum(1 for p in res["files"] if p.startswith("data/"))
        n_entry = len(res["files"]) - n_src - n_data
        print("打包输入集（%s）= src/ %d + data/ %d + 入口脚本 %d，共 %d 个文件；扫描 %d、跳过 %d"
              % (res["ref"], n_src, n_data, n_entry, len(res["files"]),
                 res["scanned"], res["skipped"]))
        if res["problems"]:
            print("!! 打包输入集内发现 %d 处命中：" % len(res["problems"]))
            for path, kind, val in res["problems"][:40]:
                print("   [%s] %-50s %s" % (kind, path[:50], val))
            return 1
        print("OK  打包输入集内禁止词/哈希指纹 0 命中；docs/ 不在集合内 → 该产物结构性不含")
        return 0

    problems = check_worktree(words, a.verbose)
    unknown = check_hex_surface(a.verbose)

    if not problems and not unknown:
        print("OK  工作区：禁止词/哈希指纹 0 命中；文档 8hex 全部可解释")
        return 0
    if problems:
        print("!! 禁止词/哈希指纹命中 %d 处：" % len(problems))
        for path, kind, val in problems:
            print("   [%s] %-50s %s" % (kind, path[:50], val))
    if unknown:
        print("!! 文档里有 %d 个 8hex token 无法解释（确认来源后写入 tools/hex_allow.txt 并注明理由）："
              % len(unknown))
        for path, line, tok in unknown[:40]:
            print("   %-50s:%-5d %s" % (path[:50], line, tok))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
