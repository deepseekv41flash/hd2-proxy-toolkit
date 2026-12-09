"""`tools/sync_release_area.py` 的换包逻辑单测（事务语义 + 伪锁兜底）。

2026-12-09 两次现场教训：
1. 旧实现先 `rmtree(current)` 再解包 ⇒ GUI 占着 `_bcrypt.pyd` 时删到一半，`current/` 变成残骸。
2. 事务式实现（整目录改名）在**没有任何进程占用**的情况下也会 `PermissionError(13)`：
   `hd2proxy` 子目录能改名、`current` 本身不能 —— 属于目录级伪锁。
⇒ 整目录改名失败时退回逐子项换位，语义仍是"先完整解包、再换位、失败可回滚"。
"""

import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import sync_release_area as sync  # noqa: E402


def _make_zip(path: Path, files: dict):
    with zipfile.ZipFile(path, "w") as zf:
        for name, body in files.items():
            zf.writestr(name, body)
    return path


def _tree(root: Path) -> dict:
    return {str(p.relative_to(root)).replace("\\", "/"): p.read_text(encoding="utf-8")
            for p in sorted(root.rglob("*")) if p.is_file()}


# ---------------------------------------------------------------- 逐子项换位

def test_swap_children_replaces_content_and_keeps_backup(tmp_path):
    cur = tmp_path / "current"
    (cur / "hd2proxy").mkdir(parents=True)
    (cur / "hd2proxy" / "hd2proxy.exe").write_text("old", encoding="utf-8")
    (cur / "hd2proxy" / "stale.txt").write_text("stale", encoding="utf-8")

    tmp = tmp_path / ".tmp"
    (tmp / "hd2proxy").mkdir(parents=True)
    (tmp / "hd2proxy" / "hd2proxy.exe").write_text("new", encoding="utf-8")
    (tmp / "hd2proxy" / "data.json").write_text("data", encoding="utf-8")

    old = tmp_path / ".old"
    sync._swap_children(cur, tmp, old)

    assert _tree(cur / "hd2proxy") == {"hd2proxy.exe": "new", "data.json": "data"}
    assert (old / "hd2proxy" / "hd2proxy.exe").read_text(encoding="utf-8") == "old"
    assert (cur / "hd2proxy" / "stale.txt").exists() is False, "旧档必须整体让位"
    assert not any(tmp.iterdir()), "临时目录应被搬空"


def test_swap_children_adds_new_child_without_touching_siblings(tmp_path):
    cur = tmp_path / "current"
    cur.mkdir()
    (cur / "keep.txt").write_text("keep", encoding="utf-8")
    tmp = tmp_path / ".tmp"
    (tmp / "hd2proxy").mkdir(parents=True)
    (tmp / "hd2proxy" / "a.dll").write_text("a", encoding="utf-8")

    sync._swap_children(cur, tmp, tmp_path / ".old")
    assert (cur / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert (cur / "hd2proxy" / "a.dll").read_text(encoding="utf-8") == "a"


def test_swap_children_rolls_back_on_failure(tmp_path, monkeypatch):
    cur = tmp_path / "current"
    (cur / "hd2proxy").mkdir(parents=True)
    (cur / "hd2proxy" / "x").write_text("old", encoding="utf-8")
    tmp = tmp_path / ".tmp"
    (tmp / "hd2proxy").mkdir(parents=True)
    (tmp / "hd2proxy" / "x").write_text("new", encoding="utf-8")
    (tmp / "zzz").mkdir()
    (tmp / "zzz" / "boom").write_text("b", encoding="utf-8")

    real = sync.os.replace
    calls = {"n": 0}

    def flaky(a, b):
        calls["n"] += 1
        if calls["n"] == 3:          # 只在第 3 次炸（第 1 项两次 replace 成功、回滚也要放行）
            raise OSError(13, "denied")
        return real(a, b)

    monkeypatch.setattr(sync.os, "replace", flaky)
    with pytest.raises(OSError):
        sync._swap_children(cur, tmp, tmp_path / ".old")
    monkeypatch.setattr(sync.os, "replace", real)
    assert (cur / "hd2proxy" / "x").read_text(encoding="utf-8") == "old", "必须回滚回旧内容"


# ---------------------------------------------------------------- 整条 extract

def test_extract_swaps_current_and_drops_old(tmp_path):
    area = tmp_path
    (area / "current" / "hd2proxy").mkdir(parents=True)
    (area / "current" / "hd2proxy" / "hd2proxy.exe").write_text("old", encoding="utf-8")
    z = _make_zip(tmp_path / "pkg.zip", {"hd2proxy/hd2proxy.exe": "new",
                                         "hd2proxy/VERSION.txt": "0.14.0-alpha.1"})

    cur, exes = sync.extract(area, z)

    assert (cur / "hd2proxy" / "hd2proxy.exe").read_text(encoding="utf-8") == "new"
    assert [p.name for p in exes] == ["hd2proxy.exe"]
    assert not list(area.glob(".current.old-*")), "旧档用完要删掉"
    assert not list(area.glob(".current.tmp-*")), "临时目录不能留"


def test_extract_falls_back_when_parent_rename_refused(tmp_path, monkeypatch):
    """整目录改名被拒（伪锁）时，必须走逐子项兜底并成功换包。"""
    area = tmp_path
    (area / "current" / "hd2proxy").mkdir(parents=True)
    (area / "current" / "hd2proxy" / "hd2proxy.exe").write_text("old", encoding="utf-8")
    z = _make_zip(tmp_path / "pkg.zip", {"hd2proxy/hd2proxy.exe": "new"})

    real = sync.os.replace

    def refuse_parent(src, dst):
        # 只拒绝「把 current 整个搬走」，其余照常
        if Path(src).name == "current":
            raise PermissionError(13, "denied")
        return real(src, dst)

    monkeypatch.setattr(sync.os, "replace", refuse_parent)
    cur, exes = sync.extract(area, z)

    assert (cur / "hd2proxy" / "hd2proxy.exe").read_text(encoding="utf-8") == "new"
    assert [p.name for p in exes] == ["hd2proxy.exe"]
    assert not list(area.glob(".current.old-*"))


def test_extract_is_idempotent_when_already_matching(tmp_path):
    area = tmp_path
    z = _make_zip(tmp_path / "pkg.zip", {"hd2proxy/hd2proxy.exe": "new"})
    sync.extract(area, z)
    stamp = (area / "current" / "hd2proxy" / "hd2proxy.exe").stat().st_mtime_ns
    sync.extract(area, z)          # 第二次应走 _matches_zip 快路径
    assert (area / "current" / "hd2proxy" / "hd2proxy.exe").stat().st_mtime_ns == stamp


def test_extract_rejects_zip_without_exe(tmp_path):
    z = _make_zip(tmp_path / "bad.zip", {"hd2proxy/readme.txt": "no exe"})
    with pytest.raises(SystemExit):
        sync.extract(tmp_path, z)
    assert not list(tmp_path.glob(".current.tmp-*")), "失败也要清掉临时目录"
