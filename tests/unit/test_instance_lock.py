"""单实例闸门单测（缺陷见 `engine/instancelock.py` 文件头）。

要锁住的四件事：
1. 第二个实例**必须**拿不到锁（跨进程也成立）—— 否则它能绑别的网卡/别的控制面端口，
   然后把 `engine.json` 顶掉，正在跑的那个实例 token 只在内存里，GUI/CLI 全 401。
2. 进程退出锁自动释放（不靠人清残留文件）。
3. `--allow-multi` 时第二个实例写 `engine.<pid>.json`，**不抢** `engine.json`。
4. 持有者信息写得进去（报错时能说人话）。
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hd2proxy.engine import control, instancelock, paths

SRC = str(Path(__file__).resolve().parents[2] / "src")


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("HD2PROXY_STATE", str(tmp_path))
    monkeypatch.setattr(paths, "_state_home", lambda: tmp_path)
    return tmp_path


# ---------------------------------------------------------------- 路径与基本形状

def test_lock_file_lives_in_state_dir(state):
    assert paths.instance_lock_file() == state / "engine.lock"


def test_acquire_writes_holder_and_release_allows_reacquire(state):
    lock = instancelock.acquire()
    try:
        text = paths.instance_lock_file().read_text(encoding="utf-8").strip()
        pid = int(text.split()[0])
        assert pid == os.getpid()
    finally:
        lock.release()
    again = instancelock.acquire()          # 释放后能再拿
    again.release()


def test_context_manager_releases(state):
    with instancelock.acquire():
        pass
    instancelock.acquire().release()


# ---------------------------------------------------------------- 跨进程互斥

HOLDER = """
import sys, time
sys.path.insert(0, sys.argv[1])
from hd2proxy.engine import instancelock
lock = instancelock.acquire()
print("HELD", flush=True)
time.sleep(30)
"""


@pytest.fixture
def holder(state):
    env = dict(os.environ, HD2PROXY_STATE=str(state), PYTHONPATH=SRC)
    child = subprocess.Popen([sys.executable, "-c", HOLDER, SRC],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=env, text=True)
    line = child.stdout.readline().strip()
    assert line == "HELD", child.stderr.read()
    yield child
    child.kill()
    child.wait(timeout=10)


def test_second_instance_is_refused(state, holder):
    with pytest.raises(instancelock.InstanceLockBusy) as ei:
        instancelock.acquire()
    assert ei.value.holder_pid == holder.pid, "报错里要给出占用者的 pid"
    assert ei.value.holder_started, "报错里要给出启动时间"


def test_lock_is_released_when_holder_dies(state, holder):
    holder.kill()
    holder.wait(timeout=10)
    lock = instancelock.acquire()          # 进程死了锁必须自动放开
    lock.release()


# ---------------------------------------------------------------- --allow-multi 不抢发现入口

def _server(state, multi):
    return control.ControlServer(None, port=0, multi=multi)


def _write_state(path, pid, started="2026-12-09T18:00:00"):
    path.write_text(json.dumps({"pid": pid, "port": 17897, "started_at": started}),
                    encoding="utf-8")


def test_pick_state_path_default_is_engine_json(state):
    srv = _server(state, multi=False)
    try:
        assert srv._pick_state_path() == paths.engine_state_file()
    finally:
        srv.httpd.server_close()


def test_pick_state_path_multi_avoids_clobbering_live_instance(state, holder):
    _write_state(paths.engine_state_file(), holder.pid)
    srv = _server(state, multi=True)
    try:
        picked = srv._pick_state_path()
        assert picked.name == "engine.%d.json" % os.getpid()
        assert picked != paths.engine_state_file(), "不能顶掉正在运行实例的发现入口"
    finally:
        srv.httpd.server_close()


def test_pick_state_path_multi_reuses_engine_json_when_holder_dead(state):
    _write_state(paths.engine_state_file(), 999999)
    srv = _server(state, multi=True)
    try:
        assert srv._pick_state_path() == paths.engine_state_file()
    finally:
        srv.httpd.server_close()


def test_pick_state_path_tolerates_corrupt_state(state):
    paths.engine_state_file().write_text("{not json", encoding="utf-8")
    srv = _server(state, multi=True)
    try:
        assert srv._pick_state_path() == paths.engine_state_file()
    finally:
        srv.httpd.server_close()


# ---------------------------------------------------------------- CLI 闸门

def test_allow_multi_flag_exists():
    ap = __import__("hd2proxy.engine.server", fromlist=["build_parser"]).build_parser()
    ns = ap.parse_args(["--allow-multi"])
    assert ns.allow_multi is True
    assert ap.parse_args([]).allow_multi is False
