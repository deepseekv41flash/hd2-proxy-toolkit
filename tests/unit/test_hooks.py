"""钩子等价性回归：重构后的模块必须和 M0 引擎的输出**逐字段一致**。

基准来自 `tests/fixtures/golden/`（由 M0 的 legacy_proxy.py 生成，见 make_golden.py）。
每种钩子测两条路径：
  * `spec=<dict>`（schema v2 / 单元测试用显式配置）；
  * `spec=None`（研究线旧行为：读环境变量 / runtime/*.json）—— 保证兼容与可回退。

任何一条与 golden 不一致，就说明重构改变了行为，必须修到绿再继续。
"""

import json
from pathlib import Path

import pytest

from hd2proxy.engine import model
from hd2proxy.engine.hooks import capture, inventory, items, warinfo

FIX = Path(__file__).resolve().parents[1] / "fixtures"


def _load(kind, name):
    return json.loads((FIX / kind / (name + ".json")).read_text(encoding="utf-8"))


def _golden(name):
    return _load("golden", name)


def _parse(body):
    return json.loads(body.decode("utf-8"))


# ---------------------------------------------------------------- status


def test_status_explicit_spec():
    inp = _load("inputs", "status")
    plan = _load("configs", "status_plan")
    extra = _load("configs", "status_extra")
    body, added = model.rewrite_status(json.dumps(inp).encode(), plan, extra)
    g = _golden("status")
    assert _parse(body) == g["output"]
    assert added == g["counts"]["added"]


def test_status_legacy_env(monkeypatch):
    inp = _load("inputs", "status")
    plan = _load("configs", "status_plan")
    extra = _load("configs", "status_extra")
    monkeypatch.setenv("HD2_GWE_EXTRA", json.dumps(extra, ensure_ascii=False))
    body, added = model.rewrite_status(json.dumps(inp).encode(), plan)
    g = _golden("status")
    assert _parse(body) == g["output"]
    assert added == g["counts"]["added"]


# ---------------------------------------------------------------- warinfo


def test_warinfo_explicit_spec():
    inp = _load("inputs", "warinfo")
    spec = _load("configs", "warinfo_spec")
    body, n = warinfo.apply(json.dumps(inp).encode(), spec=spec)
    g = _golden("warinfo")
    assert _parse(body) == g["output"]
    assert n == g["counts"]["changed"]


def test_warinfo_legacy_env(monkeypatch):
    inp = _load("inputs", "warinfo")
    spec = _load("configs", "warinfo_spec")
    monkeypatch.setenv("HD2_GWE_EXTRA", json.dumps(spec, ensure_ascii=False))
    body, n = warinfo.apply(json.dumps(inp).encode())
    g = _golden("warinfo")
    assert _parse(body) == g["output"]
    assert n == g["counts"]["changed"]


def test_warinfo_records_live_settings_hash(tmp_path):
    """capture.planet_settings=true 时把 live settingsHash 落盘（能力 6 的数据来源）。"""
    inp = {"planetInfos": [{"index": 5, "settingsHash": 111}, {"index": 6, "settingsHash": 222}]}
    target = tmp_path / "planet_settings.json"
    body, n = warinfo.apply(json.dumps(inp).encode(),
                            spec={"record_planet_settings": str(target)})
    assert n == 0
    doc = json.loads(target.read_text(encoding="utf-8"))
    assert doc["source"] == "live-warinfo"
    assert doc["items"] == {"5": 111, "6": 222}


# ---------------------------------------------------------------- inventory


def test_inventory_explicit_spec():
    inp = _load("inputs", "inventory")
    spec = _load("configs", "inventory_spec")
    body, added, removed = inventory.inventory_rewrite(json.dumps(inp).encode(), spec=spec)
    g = _golden("inventory")
    assert _parse(body) == g["output"]
    assert (added, removed) == (g["counts"]["added"], g["counts"]["removed"])


def test_inventory_legacy_runtime_files(monkeypatch, tmp_path):
    inp = _load("inputs", "inventory")
    spec = _load("configs", "inventory_spec")
    state = tmp_path / "inventory_inject.json"
    state.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    # 其余四类开关文件不存在 => 视作 {}，只有 inventory_inject 生效
    monkeypatch.setattr(inventory, "INV_STATE", state)
    for name in ("ATTACH_STATE", "COSMETIC_STATE", "STRATAGEM_STATE", "PROBE_STATE"):
        monkeypatch.setattr(inventory, name, tmp_path / ("missing_" + name.lower()))
    body, added, removed = inventory.inventory_rewrite(json.dumps(inp).encode())
    g = _golden("inventory")
    assert _parse(body) == g["output"]
    assert (added, removed) == (g["counts"]["added"], g["counts"]["removed"])


def test_customize_explicit_spec():
    inp = _load("inputs", "customize")
    spec = _load("configs", "customize_spec")
    body, changed = inventory.customize_rewrite(json.dumps(inp).encode(), spec=spec)
    g = _golden("customize")
    assert _parse(body) == g["output"]
    assert changed == g["counts"]["changed"]


def test_customize_refuses_zero_baseSlots_creation():
    """★ 事故防护：记录无 preset 且 baseSlots 缺失/全零时**不许新建**（否则会把配装清零）。"""
    body = json.dumps({"items": [{"mixId32": 7, "modes": [0], "activeIndex": 0,
                                  "customizations": []}]}).encode()
    for bad in (None, [0] * 8):
        spec = {"enabled": True, "edits": [{"mixId": 7, "slots": {"4": 9},
                                            "createIfMissing": True, "baseSlots": bad}]}
        assert inventory.customize_rewrite(body, spec=spec) == (None, 0), bad
    # 给出非零 baseSlots 才允许新建，且其它槽保留 base 值
    spec = {"enabled": True, "edits": [{"mixId": 7, "slots": {"4": 9},
                                        "createIfMissing": True,
                                        "baseSlots": [11, 22, 33, 44, 0, 0, 0, 0]}]}
    out, n = inventory.customize_rewrite(body, spec=spec)
    slots = json.loads(out)["items"][0]["customizations"][0]["slots"]
    assert slots == [11, 22, 33, 44, 9, 0, 0, 0] and n >= 1


def test_customize_creates_preset_when_record_exists_but_empty():
    """★ 服务端记录存在但 `customizations: []`（未改装过的武器）也要能写一个槽。

    2026-12-02 实测：测试号 LAS-22 就是这种形态，而旧实现只在"已有 preset"时改槽，
    对这种记录会静默无效（改了半天，客户端读到的东西没变）。
    """
    body = json.dumps({"items": [{"mixId32": 2112173638, "modes": [0, 0, 1, 0],
                                  "activeIndex": 0, "customizations": []}]}).encode()
    spec = {"enabled": True, "edits": [{"mixId": 2112173638, "slots": {"4": 1023838150},
                                       "allIndexes": False, "createIfMissing": True,
                                       "baseSlots": [11, 22, 33, 44, 0, 0, 0, 0]}]}
    out, changed = inventory.customize_rewrite(body, spec=spec)
    assert out is not None and changed >= 1
    item = json.loads(out)["items"][0]
    assert item["customizations"] == [{"index": 0, "slots": [11, 22, 33, 44, 1023838150, 0, 0, 0]}]


def test_customize_does_not_create_when_opted_out():
    """`createIfMissing: false` 时对空预设记录保持原样（不替用户凭空建预设）。"""
    body = json.dumps({"items": [{"mixId32": 1, "modes": [], "activeIndex": 0,
                                  "customizations": []}]}).encode()
    spec = {"enabled": True, "edits": [{"mixId": 1, "slots": {"4": 9},
                                       "createIfMissing": False}]}
    assert inventory.customize_rewrite(body, spec=spec) == (None, 0)


def test_customize_legacy_runtime_file(monkeypatch, tmp_path):
    inp = _load("inputs", "customize")
    spec = _load("configs", "customize_spec")
    state = tmp_path / "customize_inject.json"
    state.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(inventory, "CUSTOMIZE_STATE", state)
    body, changed = inventory.customize_rewrite(json.dumps(inp).encode())
    g = _golden("customize")
    assert _parse(body) == g["output"]
    assert changed == g["counts"]["changed"]


# ---------------------------------------------------------------- items


def test_items_explicit_spec():
    inp = _load("inputs", "items")
    spec = _load("configs", "items_spec")
    body, added = items.items_rewrite(json.dumps(inp).encode(), spec=spec)
    g = _golden("items")
    assert _parse(body) == g["output"]
    assert added == g["counts"]["added"]


def test_items_legacy_runtime_file(monkeypatch, tmp_path):
    inp = _load("inputs", "items")
    spec = _load("configs", "items_spec")
    state = tmp_path / "items_inject.json"
    state.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(items, "ITEMS_STATE", state)
    body, added = items.items_rewrite(json.dumps(inp).encode())
    g = _golden("items")
    assert _parse(body) == g["output"]
    assert added == g["counts"]["added"]


# ---------------------------------------------------------------- capture


def test_capture_spec_writes_files(tmp_path):
    body = b'{"warId": 801}'
    capture.capture_response("/api/WarSeason/801/Status", body, {},
                             spec={"enabled": True, "dir": str(tmp_path),
                                   "paths": ["api/"], "max_bytes": 1 << 20})
    files = list(tmp_path.glob("*.json"))
    assert len(files) == 1, files
    assert files[0].read_bytes() == body
    index = (tmp_path / "index.txt").read_text(encoding="utf-8")
    assert "/api/WarSeason/801/Status" in index


def test_capture_spec_disabled_and_filter(tmp_path):
    capture.capture_response("/api/WarSeason/801/Status", b"{}", {},
                             spec={"enabled": False, "dir": str(tmp_path),
                                   "paths": ["api/"], "max_bytes": 1 << 20})
    capture.capture_response("/api/Account/Login", b"{}", {},
                             spec={"enabled": True, "dir": str(tmp_path),
                                   "paths": ["api/WarSeason/"], "max_bytes": 1 << 20})
    assert list(tmp_path.glob("*.json")) == []


def test_capture_legacy_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HD2_GWE_DUMP", str(tmp_path))
    monkeypatch.setenv("HD2_GWE_PATHS", "/api/WarSeason/801/Status")
    capture.capture_response("/api/WarSeason/801/Status", b'{"warId": 801}', {})
    assert len(list(tmp_path.glob("*.json"))) == 1


# ---------------------------------------------------------------- 兜底


@pytest.mark.parametrize("name", ["status", "warinfo", "inventory", "items", "customize"])
def test_golden_fixture_shape(name):
    g = _golden(name)
    assert "output" in g and "counts" in g


def test_rewritten_customize_body_is_dumped(tmp_path, monkeypatch):
    """★ 审计要求：改写后的响应体必须落盘（日志只说"我改了"，文件才证明客户端收到什么）。"""
    from hd2proxy.engine import server as srv

    dumpdir = tmp_path / "dump"
    monkeypatch.setattr(srv.paths, "CUSTOMIZE_DUMP_DIR", dumpdir)
    body = json.dumps({"items": [{"mixId32": 2112173638, "modes": [0, 0, 1, 0],
                                  "activeIndex": 0,
                                  "customizations": [{"index": 0,
                                                      "slots": [0, 0, 0, 0, 1023838150, 0, 0, 0]}]}]}).encode()
    srv.Proxy._dump_customize_body(object(), body, 1)     # 不构造真 Proxy，只测该方法
    files = list(dumpdir.glob("customize_*_+1.json"))
    assert len(files) == 1
    assert json.loads(files[0].read_text(encoding="utf-8"))["items"][0]["mixId32"] == 2112173638


def test_runtime_items_catalog_is_dumped(tmp_path, monkeypatch):
    """★ 判定"可改装开关"只能用运行时目录：必须落盘（原始字节 + 解析 JSON 各一份）。

    离线 data/sources/progression_item_catalog.json 是旧 build 快照（3020 行、不含 LAS-22），
    所以运行时这份是唯一权威来源，不能只留在内存里。
    """
    import types
    from hd2proxy.engine import server as srv

    dumpdir = tmp_path / "items_catalog"
    monkeypatch.setattr(srv.paths, "ITEMS_CATALOG_DIR", dumpdir)
    doc = [{"itemId": 2112173638, "mixId": 2112173638, "progressionCategory": 1, "tags": []},
           {"itemId": 4101644410, "mixId": 4101644410, "progressionCategory": 1, "tags": []}]
    plain = json.dumps(doc).encode()
    fake = types.SimpleNamespace(_items_catalog_sha="")
    srv.Proxy._dump_items_catalog(fake, plain, plain)     # 不构造真 Proxy，只测该方法
    raw_files = list(dumpdir.glob("items_*.raw"))
    json_files = list(dumpdir.glob("items_*.json"))
    assert len(raw_files) == 1 and len(json_files) == 1
    assert raw_files[0].read_bytes() == plain            # 原始字节逐字节保留
    got = json.loads(json_files[0].read_text(encoding="utf-8"))
    assert len(got) == 2 and got[0]["mixId"] == 2112173638
    # 同一内容再来一次：跳过（幂等；轮询多次不该刷一堆文件）
    srv.Proxy._dump_items_catalog(fake, plain, plain)
    assert len(list(dumpdir.glob("items_*.json"))) == 1


def test_items_catalog_dump_keeps_gzip_raw(tmp_path, monkeypatch):
    """上游发 gzip 时：.raw 存原始 gzip 字节，.json 存解压后的目录。"""
    import gzip
    import types
    from hd2proxy.engine import server as srv

    dumpdir = tmp_path / "items_catalog"
    monkeypatch.setattr(srv.paths, "ITEMS_CATALOG_DIR", dumpdir)
    plain = json.dumps([{"mixId": 7, "progressionCategory": 1}]).encode()
    gz = gzip.compress(plain)
    fake = types.SimpleNamespace(_items_catalog_sha="")
    srv.Proxy._dump_items_catalog(fake, gz, plain)
    assert list(dumpdir.glob("items_*.raw"))[0].read_bytes() == gz
    got = json.loads(list(dumpdir.glob("items_*.json"))[0].read_text(encoding="utf-8"))
    assert got[0]["mixId"] == 7
