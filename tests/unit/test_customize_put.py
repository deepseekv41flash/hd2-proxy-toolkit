"""请求侧改装改写（DSH-WRITE-CUSTOMIZE-V1）：三道闸 + 全量重写 + 幂等。

背景结论（写在这里防止后人推翻）：
  * 响应侧改写（`hooks/inventory.py:customize_rewrite`）实测**不生效** —— 客户端自己持有状态；
  * 服务端对 modes-only PUT（body 无 customizations）是 **merge**：其后 GET 里该武器
    customizations 原样保留（2026-12-02 隔离实测）；
  * preset 级语义**未观测**，所以这里坚持「读-改-写全量」。
"""

import json

import pytest

from hd2proxy.engine.hooks import customize_put as cp

MIX = 111222333


def _spec(**kw):
    base = {"enabled": True, "edits": [{"mixId": MIX, "slots": {"4": 777}}]}
    base.update(kw)
    return base


def _cache_with(slots):
    return {MIX: {"modes": [0, 0, 1, 0], "activeIndex": 0, "src": "get",
                  "customizations": [{"index": 0, "slots": list(slots)}]}}


def _put_body(**kw):
    doc = {"mixId": MIX, "modes": [0, 0, 1, 0], "activeIndex": 0}
    doc.update(kw)
    return json.dumps(doc).encode()


def test_is_path_exact():
    assert cp.is_path("/api/Progression/Items/Customize/v2")
    assert cp.is_path("/api/Progression/Items/Customize/v2?x=1")
    assert not cp.is_path("/api/Progression/Items/Customize/v1")
    assert not cp.is_path("/api/lobby")


def test_no_cache_means_no_rewrite():
    """闸 2：没有可信 baseline 就绝不动手（尤其不能把槽写成 0）。"""
    body = _put_body()
    new_body, info, reason = cp.apply(body, _spec(), {})
    assert new_body is None and info is None and reason == cp.R_NOCACHE


def test_modes_only_put_gets_full_record_from_cache():
    """modes-only PUT + 缓存 ⇒ 补全 8 槽，只改目标槽。"""
    body = _put_body()
    new_body, info, reason = cp.apply(body, _spec(), _cache_with([11, 22, 33, 44, 55, 0, 0, 0]))
    assert reason == cp.R_OK
    doc = json.loads(new_body)
    assert doc["mixId"] == MIX                      # ★ 不能把 mixId 弄丢（服务端靠它定位武器）
    assert doc["customizations"][0]["slots"] == [11, 22, 33, 44, 777, 0, 0, 0]
    assert (info["slot"], info["from"], info["to"]) == (4, 55, 777)


def test_other_slots_are_never_touched():
    """闸 3：除目标槽外每一位都必须等于 baseline。"""
    before = [1, 2, 3, 4, 5, 6, 7, 8]
    new_body, _info, reason = cp.apply(_put_body(), _spec(), _cache_with(before))
    assert reason == cp.R_OK
    after = json.loads(new_body)["customizations"][0]["slots"]
    assert after == [1, 2, 3, 4, 777, 6, 7, 8]
    assert [a for i, a in enumerate(after) if i != 4] == [b for i, b in enumerate(before) if i != 4]


def test_inbound_customizations_win_and_refresh_cache():
    """客户端自报的 customizations 是最新事实：用它作 baseline，同时刷新缓存。"""
    cache = _cache_with([0] * 8)
    body = _put_body(customizations=[{"index": 0, "slots": [9, 8, 7, 6, 5, 0, 0, 0]}])
    cp.remember_from_put(cache, json.loads(body))
    new_body, _info, reason = cp.apply(body, _spec(), cache)
    assert reason == cp.R_OK
    assert json.loads(new_body)["customizations"][0]["slots"] == [9, 8, 7, 6, 777, 0, 0, 0]


def test_idempotent_when_value_already_matches():
    cache = _cache_with([0, 0, 0, 0, 777, 0, 0, 0])
    new_body, _info, reason = cp.apply(_put_body(), _spec(), cache)
    assert new_body is None and reason == cp.R_NOCHANGE


def test_other_weapon_passes_through():
    body = json.dumps({"mixId": MIX + 1, "modes": [0], "activeIndex": 0}).encode()
    assert cp.apply(body, _spec(), _cache_with([0] * 8))[0] is None


def test_disabled_passes_through():
    assert cp.apply(_put_body(), {"enabled": False, "edits": _spec()["edits"]},
                    _cache_with([0] * 8))[0] is None


def test_empty_customizations_with_cache_creates_preset():
    """★验收靶子的形态：记录存在但 `customizations: []`（服务端没有预设）。

    此时**没有槽值需要保护**，新建一个只填目标槽的 preset 是最小、最安全的改动
    —— 这正是客户端自己首次选配件时发的形状。闸 2 只拦"完全没有该武器记录"。
    """
    cache = {MIX: {"modes": [0, 0, 1, 0], "activeIndex": 0,
                   "customizations": [], "src": "get"}}
    new_body, _info, reason = cp.apply(_put_body(), _spec(), cache)
    assert reason == cp.R_OK
    assert json.loads(new_body)["customizations"] == [
        {"index": 0, "slots": [0, 0, 0, 0, 777, 0, 0, 0]}]
    # body 自报空 customizations 时同样可建（不必依赖缓存）
    new_body, _info, reason = cp.apply(_put_body(customizations=[]), _spec(), {})
    assert reason == cp.R_OK
    assert json.loads(new_body)["customizations"] == [
        {"index": 0, "slots": [0, 0, 0, 0, 777, 0, 0, 0]}]
    # 配置显式 createIfMissing=False 时不新建 ⇒ 无改动
    spec = {"enabled": True, "edits": [{"mixId": MIX, "slots": {"4": 777},
                                        "createIfMissing": False}]}
    assert cp.apply(_put_body(), spec, cache)[2] == cp.R_NOCHANGE


@pytest.mark.parametrize("bad", [b"", b"not-json", b"[]", b'{"mixId": 0}'])
def test_bad_bodies_fail_open(bad):
    assert cp.apply(bad, _spec(), _cache_with([0] * 8))[0] is None


def test_remember_from_get_and_put():
    cache = {}
    doc = {"items": [{"mixId32": MIX, "modes": [1, 2, 3, 4], "activeIndex": 1,
                      "customizations": [{"index": 1, "slots": [1, 2, 3]}]}]}
    assert cp.remember(cache, doc) == 1
    assert cache[MIX]["src"] == "get"
    assert cache[MIX]["customizations"][0]["slots"] == [1, 2, 3, 0, 0, 0, 0, 0]   # 补到 8 位
    assert cp.remember_from_put(cache, {"mixId": MIX, "modes": [0],
                                        "customizations": []}) == 1
    assert cache[MIX]["src"] == "put"
    # 不带 customizations 的 PUT 不刷新（它不含任何配件事实）
    assert cp.remember_from_put(cache, {"mixId": MIX, "modes": [0]}) == 0


def test_slot_index_bounds_ignored():
    """越界槽下标/非法 optionId 一律忽略（不写坏数据）。"""
    spec = {"enabled": True, "edits": [{"mixId": MIX, "slots": {"9": 5, "4": -1}}]}
    assert cp.apply(_put_body(), spec, _cache_with([0] * 8))[0] is None


def test_fresh_preset_shape_is_asserted():
    """新建分支没有 baseline ⇒ 用硬形状断言代替：恰好一组、index==0、其余 7 槽全 0。"""
    cache = {MIX: {"modes": [0, 0, 1, 0], "activeIndex": 0, "customizations": [], "src": "get"}}
    new_body, info, reason = cp.apply(_put_body(), _spec(), cache)
    assert reason == cp.R_OK
    cust = json.loads(new_body)["customizations"]
    assert len(cust) == 1 and cust[0]["index"] == 0
    assert [v for i, v in enumerate(cust[0]["slots"]) if i != 4] == [0] * 7
    assert cust[0]["slots"][4] == 777


def test_contradictory_state_aborts_fresh_write():
    """客户端说"没有预设"、缓存里却有多组 ⇒ 状态矛盾（缓存可疑）⇒ fail-open，绝不覆盖。"""
    body = _put_body(customizations=[])
    cache = {MIX: {"modes": [0, 0, 1, 0], "activeIndex": 0, "src": "get",
                   "customizations": [{"index": 0, "slots": [1] * 8},
                                      {"index": 1, "slots": [2] * 8}]}}
    new_body, _info, reason = cp.apply(body, _spec(), cache)
    assert new_body is None and reason == cp.R_ASSERT


def test_heatsink_slot_index_is_documented_as_zero_based():
    """钉死编号：slots 是 0-based，散热器 = 下标 4（不是人读的"第 5 槽"）。"""
    assert cp.SLOT_HEATSINK == 4
    las22 = [0xD9A3531E, 0x322A9233, 0x80FBE63D, 0xD65DC159, 0x53120A73, 0, 0, 0]
    assert las22[cp.SLOT_HEATSINK] == 0x53120A73
    text = cp.fmt_slots(las22)
    assert "4:0x53120A73(1393691251)" in text
