"""新 build 内容侦察：物品 / 星球效果 / GWE / 服务端配置的 diff 与基线落盘。

全部纯离线（不联网、不发请求）：`--live` 的网络拉取用 monkeypatch 替身验证。
产品边界不变：这一层只读 —— 只解析服务端响应与公共端点，不改写、不构造请求。
"""

import json

import pytest

from hd2proxy.engine import content_watch as cw


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """每个用例独立的基线目录，避免污染本机运行期状态。"""
    monkeypatch.setattr(cw.paths, "CONTENT_WATCH_DIR", tmp_path / "content_watch")
    cw.reset_cache()
    yield
    cw.reset_cache()


# --------------------------------------------------------------------------- #
# 纯函数：四路 diff
# --------------------------------------------------------------------------- #
def test_diff_items_reports_added_removed_changed():
    old = [{"itemId": 1, "progressionCategory": 1},
           {"itemId": 2, "requiredLevel": 1}]
    new = [{"itemId": 2, "requiredLevel": 5},
           {"itemId": 3, "progressionCategory": 3}]
    d = cw.diff_items(old, new)
    assert [x["itemId"] for x in d["added"]] == [3]
    assert [x["itemId"] for x in d["removed"]] == [1]
    assert d["changed"][0]["itemId"] == 2
    assert d["changed"][0]["fields"]["requiredLevel"] == {"from": 1, "to": 5}
    assert d["prev_rows"] == 2 and d["cur_rows"] == 2


def test_diff_items_keys_by_mixid_not_itemid():
    """附件共享 optionId：同一 itemId 多行，必须按 mixId 区分（不能折叠）。"""
    old = [{"itemId": 1713239419, "mixId": 1}, {"itemId": 1713239419, "mixId": 2}]
    new = old + [{"itemId": 1713239419, "mixId": 3}]
    d = cw.diff_items(old, new)
    assert d["prev_rows"] == 2 and d["cur_rows"] == 3      # 没有被折叠
    assert [x["mixId"] for x in d["added"]] == [3]
    assert all(x["itemId"] == 1713239419 for x in d["added"])


def test_annotate_item_unknown_is_not_invented():
    a = cw.annotate_item({"itemId": 424242, "mixId": 777777,
                          "progressionCategory": 3})
    assert a["known_offline"] is False
    assert a["name"] is None                 # 查不到就留空，不编造
    assert a["category_label"]               # cat3 有证据标签可显示


def test_effect_map_dedupes_and_sorts():
    doc = {"planetActiveEffects": [
        {"index": 2, "galacticEffectId": 12},
        {"index": 1, "galacticEffectId": 11},
        {"index": 1, "galacticEffectId": 10},
        {"index": 1, "galacticEffectId": 10},       # 重复
        {"index": None, "galacticEffectId": 99},    # 坏行
        "not-a-dict",
    ]}
    assert cw.effect_map(doc) == {1: [10, 11], 2: [12]}
    assert cw.effect_map({}) == {}
    assert cw.effect_map(None) == {}


def test_diff_effects_reports_ids_and_planets():
    prev = {1: [10, 11], 2: [12]}
    cur = {1: [10], 3: [99]}
    d = cw.diff_effects(prev, cur)
    assert d["added_ids"] == [99]
    assert d["removed_ids"] == [11, 12]
    assert d["new_planets"] == [3]
    assert d["planet_changes"] == [{"index": 1, "added": [], "removed": [11]}]
    assert d["prev_planets"] == 2 and d["cur_planets"] == 2


def test_diff_gwe_detects_new_and_changed():
    old = [{"id": 1, "effectType": 43, "values": [-1, 0]}]
    new = [{"id": 1, "effectType": 43, "values": [-2, 0]},
           {"id": 1437, "effectType": 1}]
    d = cw.diff_gwe(old, new)
    assert [x["id"] for x in d["added"]] == [1437]
    assert d["changed"][0]["id"] == 1
    assert d["changed"][0]["fields"]["values"] == {"from": [-1, 0], "to": [-2, 0]}


def test_diff_config_reports_section_changes():
    old = {"featureConfiguration": [{"id32": 1, "enabled": True}],
           "pollingConfiguration": [{"id32": 9, "interval": 5}],
           "matchMakingConfiguration": {"a": 1}}
    new = {"featureConfiguration": [{"id32": 1, "enabled": True},
                                    {"id32": 2, "enabled": True}],
           "pollingConfiguration": [{"id32": 9, "interval": 7}],
           "matchMakingConfiguration": {"a": 2}}
    d = cw.diff_config(old, new)
    by = {s["section"]: s for s in d["sections"]}
    assert by["featureConfiguration"]["counts"]["added"] == 1
    assert by["featureConfiguration"]["added"][0]["id32"] == 2
    assert by["pollingConfiguration"]["changed"][0]["id"] == 9
    assert by["matchMakingConfiguration"]["opaque"] is True
    assert cw.diff_config(old, dict(old))["sections"] == []


# --------------------------------------------------------------------------- #
# 落盘：首次只建基线，之后才有 diff
# --------------------------------------------------------------------------- #
def test_record_items_first_capture_is_not_all_added():
    rows = [{"itemId": 1, "progressionCategory": 1}]
    rep = cw.record_items(rows)
    assert rep["first_capture"] is True
    assert rep["added"] == []                       # 不能把全部行报成新增
    assert rep["counts"]["added"] == 0
    assert rep["counts"]["rows"] == 1
    assert cw.record_items(rows) is None            # 同内容不重复落

    rep2 = cw.record_items(rows + [{"itemId": 2, "progressionCategory": 3}])
    assert rep2["first_capture"] is False
    assert rep2["counts"]["added"] == 1
    assert rep2["added"][0]["itemId"] == 2
    assert rep2["prev_sha16"] == rep["sha16"]


def test_record_status_diff():
    a = {"warId": 801, "time": 1,
         "planetActiveEffects": [{"index": 1, "galacticEffectId": 10}]}
    b = {"warId": 801, "time": 2,
         "planetActiveEffects": [{"index": 1, "galacticEffectId": 10},
                                 {"index": 2, "galacticEffectId": 1433}]}
    assert cw.record_status(a)["first_capture"] is True
    assert cw.record_status(a) is None
    rep = cw.record_status(b)
    assert rep["first_capture"] is False
    assert rep["counts"]["added"] == 1
    assert rep["added_ids"][0]["id"] == 1433
    assert rep["new_planets"] == [2]


def test_record_status_survives_json_roundtrip():
    """基线落盘后键会变字符串：重启后同内容不能再报「新星」（2026-12-09 实测 bug）。"""
    doc = {"warId": 801, "time": 1,
           "planetActiveEffects": [{"index": 1, "galacticEffectId": 10},
                                   {"index": 2, "galacticEffectId": 11}]}
    assert cw.record_status(doc)["first_capture"] is True
    cw.reset_cache()                       # 模拟引擎重启：内存缓存清空，只能从盘读
    assert cw.record_status(doc) is None   # 同内容必须无 diff

    doc2 = {"warId": 801, "time": 2,
            "planetActiveEffects": [{"index": 1, "galacticEffectId": 10},
                                    {"index": 2, "galacticEffectId": 11},
                                    {"index": 3, "galacticEffectId": 12}]}
    rep = cw.record_status(doc2)
    assert rep["new_planets"] == [3]       # 真的新增才报，且只报这一颗
    assert rep["counts"]["added"] == 1


def test_record_gwe_and_config():
    assert cw.record_gwe([{"id": 1, "effectType": 1}])["first_capture"] is True
    rep = cw.record_gwe([{"id": 1, "effectType": 1}, {"id": 2, "effectType": 2}])
    assert rep["counts"]["added"] == 1
    assert rep["counts"]["rows"] == 2

    cfg = {"featureConfiguration": [{"id32": 1, "enabled": True}]}
    assert cw.record_config(cfg)["first_capture"] is True
    rep2 = cw.record_config({"featureConfiguration": [
        {"id32": 1, "enabled": True}, {"id32": 2, "enabled": True}]})
    assert rep2["first_capture"] is False
    assert rep2["counts"]["added"] == 1


# --------------------------------------------------------------------------- #
# 引擎旁路：绝不抛异常 / 免游戏拉取
# --------------------------------------------------------------------------- #
def test_observe_response_never_raises_on_garbage():
    assert cw.observe_response("/api/Progression/items", b"{not json") is None
    assert cw.observe_response("/api/Progression/items", b"") is None
    assert cw.observe_response("/nope", b"whatever") is None
    assert cw.observe_response("/api/WarSeason/801/Status", b"[]") is None


def test_watch_live_records_all_four(monkeypatch):
    from hd2proxy.engine import live as live_mod

    docs = {
        "/api/Progression/items": [{"itemId": 1, "progressionCategory": 1}],
        "/api/WarSeason/801/Status": {
            "warId": 801, "time": 1,
            "planetActiveEffects": [{"index": 1, "galacticEffectId": 10}]},
        "/api/WarSeason/GalacticWarEffects": [{"id": 1, "effectType": 1}],
        "/api/Configuration/GameClient": {
            "featureConfiguration": [{"id32": 1, "enabled": True}]},
    }
    monkeypatch.setattr(live_mod, "https_get",
                        lambda host, path, timeout=None: docs[path])
    out = cw.watch_live(timeout=1)
    assert out["errors"] == {}
    assert set(out["results"]) == {"items", "status", "gwe", "config"}
    assert all(v and v["first_capture"] for v in out["results"].values())


def test_watch_live_isolates_single_endpoint_failure(monkeypatch):
    from hd2proxy.engine import live as live_mod

    def fake(host, path, timeout=None):
        if path == "/api/WarSeason/GalacticWarEffects":
            raise RuntimeError("boom")
        return []

    monkeypatch.setattr(live_mod, "https_get", fake)
    out = cw.watch_live(timeout=1)
    assert "gwe" in out["errors"]
    assert "boom" in out["errors"]["gwe"]


# --------------------------------------------------------------------------- #
# 报告 / 离线复算
# --------------------------------------------------------------------------- #
def test_format_report_lists_all_sections():
    cw.record_items([{"itemId": 1, "progressionCategory": 1}])
    cw.record_status({"warId": 801, "time": 1,
                      "planetActiveEffects": [{"index": 1, "galacticEffectId": 10}]})
    txt = cw.format_report(cw.report(), limit=5)
    for title in ("物品目录", "星球效果", "效果定义表", "服务端配置"):
        assert title in txt
    assert "首次抓取" in txt


def test_diff_item_files_offline(tmp_path):
    old = tmp_path / "old.json"
    new = tmp_path / "new.json"
    old.write_text(json.dumps([{"itemId": 1}]), encoding="utf-8")
    new.write_text(json.dumps([{"itemId": 1}, {"itemId": 2}]), encoding="utf-8")
    rep = cw.diff_item_files(old, new)
    assert rep["items"]["last_diff"]["counts"]["added"] == 1
    assert rep["items"]["last_diff"]["added"][0]["itemId"] == 2


def test_diff_item_files_rejects_bad_input(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
    rep = cw.diff_item_files(bad, bad)
    assert "error" in rep
