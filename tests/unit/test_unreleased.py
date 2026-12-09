"""未上架内容补录（目录追加 + 库存行）单测。

2026-12-09 实机：9 条 BUZZARD 目录行 + 9 行库存全部注入成功，但军械库只出 5 张卡 ——
因为卡片标题取客户端战备行的显示名 locid，本 build 只有 5 条有文案。
故补录表把"能出卡"的写 inject=true，"缺文案 / 不单独出卡"的写 inject=false + why。
本测试锁死三件事：表只展开 inject=true、目录追加与库存行同源、显式配置优先。
"""

import json

import pytest

from hd2proxy.engine import config, unreleased
from hd2proxy.engine.hooks import inventory as inv_hook

TABLE = {
    "version": 1,
    "families": [{
        "key": "buzzard", "template": 1238358532,
        "members": [
            {"itemId": 4092289539, "title": "BUZZARD 200KG BOMBING RUN", "inject": True},
            {"itemId": 1595311067, "title": "BUZZARD PURSUIT MISSILE STRIKE", "inject": True},
            {"itemId": 1790243961, "title": None, "inject": False, "why": "无文案"},
            {"itemId": 2218957487, "title": "BUZZARD REARM", "template": 3837064536,
             "inject": False, "why": "补弹行不单独出卡"},
        ],
    }],
}


@pytest.fixture(autouse=True)
def _reset():
    unreleased._cache["path"] = None
    unreleased._cache["doc"] = None
    yield
    unreleased._cache["path"] = None
    unreleased._cache["doc"] = None


@pytest.fixture
def table(tmp_path, monkeypatch):
    p = tmp_path / "unreleased_stratagems.json"
    p.write_text(json.dumps(TABLE), encoding="utf-8")
    return p


# ---------------------------------------------------------------- 表展开

def test_bundled_table_is_wellformed():
    doc = unreleased.load()
    assert doc, "data/catalogs/unreleased_stratagems.json 必须能读"
    rows = unreleased.members(doc, include_hidden=True)
    assert len(rows) >= 9, "BUZZARD 全族 9 条都要在表里"
    live = unreleased.members(doc)
    assert 5 <= len(live) < len(rows), "只有带文案的条目才 inject"
    for r in live:
        assert r["itemId"] > 0 and r["template"] > 0
    for r in rows:
        assert r["title"] or not r["title"], "title 可以是 None"


def test_bundled_hidden_rows_carry_reason():
    doc = unreleased.load()
    fam = doc["families"][0]
    hidden = [m for m in fam["members"] if not m.get("inject")]
    assert hidden, "本 build 应有不能出卡的条目"
    for m in hidden:
        assert str(m.get("why") or "").strip(), "隐藏条目必须写 why（别让后人再猜）"


def test_members_only_injectable(table):
    rows = unreleased.members(unreleased.load(table))
    assert [r["itemId"] for r in rows] == [4092289539, 1595311067]


def test_catalog_adds_shape(table):
    adds = unreleased.catalog_adds(unreleased.load(table))
    assert adds["template"] == 1238358532
    assert adds["add"] == [{"id": 4092289539, "template": 1238358532},
                           {"id": 1595311067, "template": 1238358532}]


def test_catalog_adds_per_member_template(table):
    adds = unreleased.catalog_adds(unreleased.load(table), include_hidden=True)
    rearm = [a for a in adds["add"] if a["id"] == 2218957487]
    assert rearm and rearm[0]["template"] == 3837064536, "逐条 template 覆盖必须生效"


def test_inventory_mixids_match_item_ids(table):
    ids = unreleased.inventory_mixids(unreleased.load(table))
    assert ids == [4092289539, 1595311067], "补录行 itemId == mixId，库存键同名"


def test_summary_counts(table):
    s = unreleased.summary(unreleased.load(table))
    assert s == {"total": 4, "inject": 2, "hidden": 2}


def test_missing_table_is_not_fatal(tmp_path):
    doc = unreleased.load(tmp_path / "nope.json")
    assert doc == {}
    assert unreleased.catalog_adds(doc) is None
    assert unreleased.members(doc) == []
    assert unreleased.inventory_mixids(doc) == []


def test_broken_table_is_not_fatal(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    assert unreleased.load(p) == {}


def test_members_skips_rows_without_int_id():
    doc = {"families": [{"template": 7, "members": [
        {"itemId": "abc", "inject": True},
        {"itemId": 0, "inject": True},
        {"id": 123, "inject": True},          # 字段名写错 ⇒ 跳过，不要猜
        {"itemId": 456, "inject": True},
    ]}]}
    assert [r["itemId"] for r in unreleased.members(doc)] == [456]


# ---------------------------------------------------------------- 配置接线

def test_unlock_all_pulls_in_unreleased(table, monkeypatch):
    monkeypatch.setattr(unreleased, "TABLE_PATH", table)
    prof = config.default_profile()
    prof["inventory"]["unlock_all"] = True
    spec = config.to_engine_spec(prof)
    assert spec.items is not None, "补录应直接落到目录追加 spec"
    assert [a["id"] for a in spec.items["add"]] == [4092289539, 1595311067]
    assert spec.items["template"] == 1238358532
    assert spec.inventory["unlockAll"]["extraMixIds"] == [4092289539, 1595311067]


def test_unreleased_switch_off(table, monkeypatch):
    monkeypatch.setattr(unreleased, "TABLE_PATH", table)
    prof = config.default_profile()
    prof["inventory"]["unlock_all"] = True
    prof["inventory"]["unlock_unreleased"] = False
    spec = config.to_engine_spec(prof)
    assert spec.items is None
    assert "extraMixIds" not in spec.inventory["unlockAll"]


def test_explicit_items_win_over_table(table, monkeypatch):
    monkeypatch.setattr(unreleased, "TABLE_PATH", table)
    prof = config.default_profile()
    prof["inventory"]["unlock_all"] = True
    prof["items"] = {"template": 42, "add": [{"id": 777}]}
    spec = config.to_engine_spec(prof)
    assert [a["id"] for a in spec.items["add"]] == [777], "用户点名了就照他的来"
    assert "extraMixIds" not in spec.inventory["unlockAll"]


def test_no_unlock_all_means_no_unreleased(table, monkeypatch):
    monkeypatch.setattr(unreleased, "TABLE_PATH", table)
    prof = config.default_profile()
    spec = config.to_engine_spec(prof)
    assert spec.items is None


@pytest.mark.parametrize("value,ok", [(True, True), (False, True), ("yes", False), (1, False)])
def test_validation_unlock_unreleased(value, ok):
    prof = config.default_profile()
    prof["inventory"]["unlock_unreleased"] = value
    _doc, errors, _warn = config.validate(prof)
    assert (not errors) is ok, errors


# ---------------------------------------------------------------- 库存钩子

def test_inventory_hook_injects_unreleased_first(table, monkeypatch):
    monkeypatch.setattr(unreleased, "TABLE_PATH", table)
    prof = config.default_profile()
    prof["inventory"]["unlock_all"] = True
    spec = config.to_engine_spec(prof)
    raw = json.dumps({"items": [{"mixId": 897894480, "amount": 1,
                                 "isDiscovered": False}]}).encode()
    body, added, _removed = inv_hook.inventory_rewrite(raw, spec=spec.inventory)
    rows = json.loads(body)["items"]
    mixids = [r["mixId"] for r in rows]
    # 原有行保持在前，补录行排在**所有新增行之前**（与手写 inventory.stratagems 的优先级一致，
    # 避免库存接近 4096 上限时被截掉）
    assert mixids[:3] == [897894480, 4092289539, 1595311067]
    assert added >= 2
    assert all(r["isDiscovered"] is False for r in rows)
