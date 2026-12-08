"""CLI 入口（M1）：引擎 / 安装 / 还原 / 证书 / profile / 运行期状态 / 验收。

设计：GUI（M2）只是这些能力的图形壳，**所有动作都能在命令行完成**，便于脚本、CI 与排障。

常用：
  python -m hd2proxy gui                              # 打开图形界面（M2/M3）
  python -m hd2proxy info                             # 版本与路径
  python -m hd2proxy profiles                         # 列出本机 profile
  python -m hd2proxy profiles list                    # 列出本机 profile
  python -m hd2proxy migrate                          # 旧 config.json/runtime -> profile
  python -m hd2proxy certs status                     # 证书状态（有效期/指纹/告警）
  python -m hd2proxy certs renew                      # 重新签发（ca 模式；默认 2 天，可 --days 7）
  python -m hd2proxy install --profile <p> --dry-run   # 只打印将改动什么（安全）
  python -m hd2proxy install --profile <p>             # 真安装（需要一次 UAC）
  python -m hd2proxy preview --profile <p>             # 离线预演：不开游戏看会改什么
  python -m hd2proxy live                              # 拉当前战况（无需游戏）+ 推荐可点靶星
  python -m hd2proxy engine --profile <p>              # 起引擎（前台）
  python -m hd2proxy status                            # 读运行中引擎状态
  python -m hd2proxy verify                            # 三连验收（TLS/CRL/Status）
  python -m hd2proxy shutdown                          # 让引擎优雅退出
  python -m hd2proxy uninstall --dry-run               # 还原（先看计划）

注意：源码树内使用需 `set PYTHONPATH=src`（或用 `pip install -e .`）。
"""

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
ROOT = SRC.parent
ENGINE = SRC / "hd2proxy" / "engine" / "legacy_proxy.py"
TOOLS = ROOT / "tools"

from hd2proxy.engine import (certs, config as cfgmod, installer,  # noqa: E402
                             live as live_mod, logutil as logutil_mod, paths,
                             preview as preview_mod,
                             save_export as saveexport_mod,
                             save_preview as savepreview_mod, sysprobe)

OK, FAIL = 0, 2


# ---------------------------------------------------------------- 小工具


def _out(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _state():
    p = paths.engine_state_file()
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def _api(path, method="GET", body=None, token=None, url=None, timeout=90):
    state = _state() or {}
    base = (url or state.get("url") or "").rstrip("/")
    token = token or state.get("token")
    if not base:
        raise RuntimeError("没有发现运行中的引擎（%s 不存在）；先启动 engine" % paths.engine_state_file())
    data = None
    headers = {"X-HD2-Token": token or ""}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    # 本机控制面必须绕过系统代理（Windows 上 urllib 会读注册表里的代理设置）
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 401:
            # 现场踩过（2026-11-20）：另一个引擎实例覆盖了 engine.json，运行中引擎的随机 token
            # 随之丢失 —— GUI/CLI 全部 401，但引擎其实还在正常服务游戏。把「怎么办」写清楚。
            raise RuntimeError(
                "控制面拒绝鉴权（HTTP 401）：状态文件里的 token 与运行中的引擎不匹配。"
                "常见原因是另一个引擎实例覆盖了 %s。请重启引擎（GUI「停止引擎」→「启动引擎」），"
                "或删除该文件后重启引擎。" % paths.engine_state_file()) from None
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")
        except Exception:                       # noqa: BLE001 - 读错误体失败不影响报错
            pass
        raise RuntimeError("控制面请求失败（HTTP %d）：%s"
                           % (e.code, detail.strip() or e.reason)) from None


def _run_script(path, extra):
    cmd = [sys.executable, str(path)] + list(extra)
    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return subprocess.call(cmd, cwd=str(ROOT), env=env)


def _load_profile(path):
    if not path:
        return None
    return cfgmod.load_profile_file(path)


def _default_profile_doc():
    """没有显式 ``--profile`` 时，尽量读**默认 profile**（GUI 用的那份）。

    为什么：install 是独立进程，以前不传 --profile 就直接 ``listen_ip="auto"``；
    而 TUN / 路由模式加速器会把默认路由转到虚拟网卡，auto 会解析成 198.18.x / 172.19.x，
    hosts 被写成那个地址 → 游戏连不到引擎（实测见 RELEASE-v0.4.1-alpha.5）。
    默认 profile 里通常已有显式 listen_ip（或至少是同一份配置口径），优先用它。
    """
    path = cfgmod.profile_path("default")
    if not path.is_file():
        return None
    try:
        return cfgmod.load_profile_file(path)
    except Exception:                           # noqa: BLE001 - 坏 profile 不该拦住 install
        return None


def _install_context(a):
    """组装 install/uninstall 需要的 host / listenIp / cert_dir / days / scope。"""
    profile = _load_profile(getattr(a, "profile", ""))
    if profile is None and not getattr(a, "profile", ""):
        profile = _default_profile_doc()
    if profile:
        proxy = profile["proxy"]
        host = proxy["host"]
        listen_value = proxy.get("listen_ip") or "auto"
        days = profile["cert"]["days"]
        scope = a.scope or "LocalMachine"
    else:
        host = certs.DEFAULT_HOST
        listen_value = "auto"
        days = 2
        scope = a.scope or "LocalMachine"
    if getattr(a, "listen_ip", ""):
        listen_value = a.listen_ip
    if getattr(a, "host", ""):
        host = a.host
    listen_ip = sysprobe.resolve_listen_ip(listen_value)
    cert_dir = Path(a.cert_dir) if getattr(a, "cert_dir", "") else (paths.state_dir() / "certs")
    return {"profile": profile, "host": host, "listen_ip": listen_ip,
            "cert_dir": cert_dir, "days": days, "scope": scope}


def _cli_hint():
    """提示语里该写的命令前缀：打包版是 hd2proxy.exe，源码树是 python -m hd2proxy。

    为什么需要：冻结版里 CLI 自己也打「python -m hd2proxy install …」，用户照抄会失败
    （打包版没有 python 环境/源码树）—— 实测打包 GUI 的「证书签发」弹窗就是这条 ✓
    """
    return "hd2proxy.exe" if getattr(sys, "frozen", False) else "python -m hd2proxy"


def _build_plan(ctx):
    cert_dir = ctx["cert_dir"]
    session = cert_dir / "session.json"
    if not session.exists():
        raise RuntimeError("没有会话证书（%s）；先跑 `%s certs renew --cert-dir %s`"
                           % (session, _cli_hint(), cert_dir))
    info = json.loads(session.read_text(encoding="utf-8"))
    thumbprint = info.get("thumbprint_sha1") or ""
    if len(thumbprint.replace(" ", "")) != 40:
        raise RuntimeError("session.json 里没有有效指纹，请重新签发证书")
    return installer.build_plan(
        host=ctx["host"], listen_ip=ctx["listen_ip"], cert_dir=cert_dir,
        thumbprint=thumbprint, scope=ctx["scope"],
        backup_dir=paths.state_dir() / "hosts-backups",
    )


def _print_action(title, result):
    print("== %s：%s ==" % (title, "OK" if result.ok else "FAIL"))
    for i, step in enumerate(result.steps, 1):
        print("  %d. %s" % (i, step))
    if result.error:
        print("  error: %s" % result.error)


# ---------------------------------------------------------------- 命令


def cmd_info(_a):
    import hd2proxy
    state = _state()
    _out({
        "version": hd2proxy.__version__,
        "repo": str(ROOT),
        "engine_script": str(ENGINE),
        "data_dir": str(paths.DATA_DIR),
        "state_dir": str(paths.state_dir()),
        "certs(repo)": str(paths.CERT_DIR),
        "certs(install default)": str(paths.state_dir() / "certs"),
        "legacy_config": str(paths.LEGACY_DIR / "config.example.json"),
        "catalogs": str(paths.CATALOGS_DIR),
        "profiles": len(cfgmod.list_profiles()),
        "engine_running": bool(state),
        "engine": state,
    })
    return OK


def cmd_engine(a):
    """起引擎。打包版（frozen）没有 src/ 树，直接在进程内调 server.main。"""
    if getattr(sys, "frozen", False):
        from hd2proxy.engine import server
        return server.main(a.rest)
    return _run_script(ENGINE, a.rest)


def _dev_only(name):
    """selftest / gate 是源码树工具，打包版不含；明确提示而不是报文件找不到。"""
    if getattr(sys, "frozen", False):
        print("%s 是源码树里的开发工具，打包版不含；请在仓库里跑 "
              "`python -m hd2proxy %s`" % (name, name))
        return True
    return False


def cmd_selftest(a):
    if _dev_only("selftest"):
        return FAIL
    return _run_script(TOOLS / "run_selftests.py", a.rest)


def cmd_gate(a):
    if _dev_only("gate"):
        return FAIL
    return _run_script(TOOLS / "check_gate.py", a.rest)


def cmd_profiles(a):
    if a.action == "list":
        _out({"profiles": cfgmod.list_profiles(), "dir": str(cfgmod.profile_dir()),
              "active_hint": str(paths.engine_state_file())})
        return OK
    if a.action == "path":
        print(cfgmod.profile_dir())
        return OK
    if a.action == "show":
        p = cfgmod.profile_path(a.name)
        if not p.exists():
            print("不存在：%s" % p)
            return FAIL
        _out(cfgmod.load_profile_file(p))
        return OK
    if a.action == "new":
        p = cfgmod.profile_path(a.name)
        if p.exists() and not a.force:
            print("已存在：%s（加 --force 覆盖）" % p)
            return FAIL
        cfgmod.save_profile(a.name, cfgmod.default_profile(name=a.name))
        print("已创建：%s" % p)
        return OK
    print("未知操作：%s" % a.action)
    return FAIL


def cmd_migrate(a):
    cfg_path = Path(a.config) if a.config else (paths.LEGACY_DIR / "config.example.json")
    runtime = Path(a.runtime) if a.runtime else paths.RUNTIME
    extra = os.environ.get("HD2_GWE_EXTRA")
    profile, notes = cfgmod.from_legacy(cfg_path, runtime, extra)
    out = Path(a.out) if a.out else cfgmod.profile_path(a.name or "migrated")
    cfgmod.save_profile_file(out, profile)
    print("已迁移 -> %s" % out)
    for note in notes:
        print("  · %s" % note)
    return OK


def cmd_certs(a):
    cert_dir = Path(a.cert_dir) if a.cert_dir else (paths.state_dir() / "certs")
    if a.action == "status":
        # 一次性命令：顺手查一次根存储（certutil 约 60–120ms），否则 ``trusted`` 恒为 null，
        # 现场会误读成「信任状态不明」。控制面 /status 是 GUI 轮询热路径，仍保持默认不查。
        _out(certs.cert_status(cert_dir, check_trust=True))
        return OK
    if a.action == "renew":
        try:
            report = certs.generate_session(cert_dir, host=a.host, days=a.days,
                                            max_days=a.days, force=True, mode="ca")
        except Exception as e:      # noqa: BLE001
            print("签发失败：%r" % (e,))
            return FAIL
        _out({k: report.get(k) for k in ("mode", "host", "not_before", "not_after",
                                         "thumbprint_sha1", "self_check", "stray_keys")})
        print("证书目录：%s" % cert_dir)
        print("下一步：%s install --cert-dir %s（安装 hosts + 信任证书）"
              % (_cli_hint(), cert_dir))
        return OK
    print("未知操作：%s" % a.action)
    return FAIL


def cmd_customize_put(a):
    """DSH-WRITE-CUSTOMIZE-V1 的运维入口：看备份 / 生成还原配置。

    为什么需要：这个功能写的是**服务端存档**。出问题时要能一眼看到"写之前是什么"，
    并能把某个武器还原回去 —— 而不是让人去手改 JSON。
    """
    from .engine import paths as _paths
    from .engine.hooks import customize_put as customize_put_mod
    bak = _paths.CUSTOMIZE_PUT_BACKUP
    if a.action == "show":
        rows = []
        try:
            for line in bak.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
        except FileNotFoundError:
            print("还没有任何改写备份（%s 不存在）" % bak)
            return OK
        except Exception as e:                      # noqa: BLE001
            print("备份读取失败：%r" % (e,))
            return FAIL
        if a.mix_id:
            rows = [r for r in rows if int(r.get("mixId") or 0) == int(a.mix_id)]
        rows = rows[-max(1, a.limit):]
        if a.json:
            _out(rows)
            return OK
        if not rows:
            print("没有匹配的记录")
            return OK
        for r in rows:
            print("%s  mixId=%s 槽%s(0-based) 0x%08X(%s) → 0x%08X(%s)   (cache=%s@%s)"
                  % (r.get("ts"), r.get("mixId"), r.get("slot"),
                     int(r.get("from") or 0), r.get("from"),
                     int(r.get("to") or 0), r.get("to"),
                     r.get("cache_src"), r.get("cache_ts")))
            print("    写前 8 槽: %s" % (r.get("slots_before_hex")
                                      or customize_put_mod.fmt_slots(r.get("slots_before"))))
            print("    写后 8 槽: %s" % customize_put_mod.fmt_slots(r.get("slots_after")))
            before = (r.get("before") or {}).get("customizations") or []
            print("    写前预设: %s" % (json.dumps(before, ensure_ascii=False),))
        print(chr(10) + "备份文件：%s" % bak)
        return OK

    if a.action == "restore":
        if not a.mix_id:
            print("restore 需要 --mix-id")
            return FAIL
        try:
            rows = [json.loads(ln) for ln in bak.read_text(encoding="utf-8").splitlines() if ln.strip()]
        except FileNotFoundError:
            print("没有备份可还原（%s 不存在）" % bak)
            return FAIL
        mine = [r for r in rows if int(r.get("mixId") or 0) == int(a.mix_id)]
        if not mine:
            print("备份里没有 mixId=%d 的记录" % int(a.mix_id))
            return FAIL
        # 取**最早那次写之前**的状态 —— 那才是我们动手前的样子
        first = mine[0]
        before = first.get("before") or {}
        presets = before.get("customizations") or []
        edit = {"mixId": int(a.mix_id)}
        if not presets:
            edit["clearPresets"] = True          # 原本就没有预设 ⇒ 清空即可
        else:
            active = int(before.get("activeIndex") or 0)
            target = next((c for c in presets if int(c.get("index", 0)) == active), presets[0])
            slots = {str(i): int(v) for i, v in enumerate(target.get("slots") or []) if int(v or 0) > 0}
            if not slots:
                edit["clearPresets"] = True
            else:
                edit["slots"] = slots
        snippet = {"experimental": {"customizePut": {"enabled": True, "edits": [edit]}}}
        print("还原配置（写回 %s 时的状态）：" % first.get("ts"))
        print(json.dumps(snippet, ensure_ascii=False, indent=1))
        if a.profile:
            prof = config.load_profile_file(a.profile)
            exp = prof.setdefault("experimental", {})
            cp = exp.setdefault("customizePut", {})
            cp["enabled"] = True
            cp["edits"] = [edit]
            config.save_profile_file(a.profile, prof)
            print(chr(10) + "已写入 profile：%s" % a.profile)
            print("下一步：重启引擎 → 进入游戏对该武器做一次会触发写入的动作（如切换射击模式）"
                  " → 值即被写回服务端。")
        else:
            print(chr(10) + "（未加 --profile，仅打印；要直接写入请加 --profile <path>）")
        return OK

    print("未知操作：%s" % a.action)
    return FAIL


def cmd_install(a):
    # 提权子进程分支：父进程写好 plan 后以管理员重跑本命令
    if a.plan:
        if not sysprobe.is_admin():
            print("错误：--elevated 子进程必须以管理员身份运行")
            return FAIL
        plan = installer.plan_from_dict(json.loads(Path(a.plan).read_text(encoding="utf-8")))
        result = installer.run_install_as_admin(plan)
        _print_action("安装（提权）", result)
        return OK if result.ok else FAIL

    ctx = _install_context(a)
    print("目标：host=%s listenIp=%s certDir=%s scope=%s"
          % (ctx["host"], ctx["listen_ip"], ctx["cert_dir"], ctx["scope"]))
    session = ctx["cert_dir"] / "session.json"
    if not session.exists():
        print("没有会话证书，先签发（ca 模式 %d 天）..." % ctx["days"])
        try:
            certs.generate_session(ctx["cert_dir"], host=ctx["host"], days=ctx["days"],
                                   max_days=ctx["days"],
                                   force=True, mode="ca")
        except Exception as e:      # noqa: BLE001
            print("签发失败：%r" % (e,))
            return FAIL
    plan = _build_plan(ctx)
    if a.dry_run:
        print("\n== 安装计划（dry-run，不改系统）==")
        for i, step in enumerate(installer.plan_steps(plan), 1):
            print("  %d. %s" % (i, step))
        state = installer.verify_system_state(plan)
        print("\n== 当前系统状态 ==")
        _out(state)
        return OK
    result = installer.install(plan)
    _print_action("安装", result)
    if result.ok:
        print("\n下一步：%s engine --profile <profile> --cert-dir %s"
              % (_cli_hint(), ctx["cert_dir"]))
    return OK if result.ok else FAIL


def cmd_uninstall(a):
    if a.plan:
        if not sysprobe.is_admin():
            print("错误：--elevated 子进程必须以管理员身份运行")
            return FAIL
        plan = installer.plan_from_dict(json.loads(Path(a.plan).read_text(encoding="utf-8")))
        result = installer.run_uninstall_as_admin(plan)
        _print_action("还原（提权）", result)
        return OK if result.ok else FAIL

    ctx = _install_context(a)
    plan = _build_plan(ctx)
    if a.dry_run:
        print("== 还原计划（dry-run，不改系统）==")
        state = installer.verify_system_state(plan)
        _out(state)
        print("将执行：删 hosts 里 `# hd2proxy` 行 + 从证书存储删除指纹 %s"
              % plan.thumbprint)
        return OK
    result = installer.uninstall(plan)
    _print_action("还原", result)
    if result.ok:
        print("提示：certs 文件仍在 %s，如需彻底清理请自行删除该目录" % ctx["cert_dir"])
    return OK if result.ok else FAIL


def cmd_hosts(a):
    """hosts 劫持的三种操作（**只碰 hosts 里我们那一行**，不碰证书）。

    存在的理由（2026-11-26 实机）：mod 线要"不开代理时游戏直连官方服"，
    但 hosts 被我们改写后，引擎没起就没人监听 ⇒ 游戏连不上。
    `hosts off` 就是那个"恢复直连"的一键动作；`hosts on` 再切回来。
    """
    from .engine import hosts as hosts_mod
    from .engine import elevation, sysprobe

    action = getattr(a, "hosts_cmd", "") or "status"

    if action == "status":
        try:
            text = hosts_mod.read_hosts()
        except OSError as e:
            print("读取 hosts 失败：%r" % (e,))
            return FAIL
        info = hosts_mod.find_marker(text)
        if not info:
            print("hosts：未劫持（游戏直连官方服）")
            return OK
        state = "已注释（不生效）" if info.get("commented") else "生效中"
        print("hosts：%s → %s（第 %d 行，%s）"
              % (info.get("ip") or "?", info.get("host") or "?", info.get("line_no"), state))
        print("路径：%s" % hosts_mod.hosts_path())
        return OK

    if action == "off":
        if not (a.elevated or sysprobe.is_admin()):
            res = elevation.relaunch_self("hosts", "off", "--elevated")
            if res.get("cancelled"):
                print("已取消：未获得管理员权限，hosts 未改动")
                return FAIL
            if res.get("launched") and res.get("exit_code") == 0:
                print("hosts 已还原（游戏直连官方服）")
                return OK
            print("还原失败：%s" % (res.get("error") or "exit=%s" % res.get("exit_code")))
            return FAIL
        result = hosts_mod.remove_marker()
        if not result.get("ok"):
            print("还原失败：%s" % result.get("error"))
            return FAIL
        print("hosts 已还原：删除 %d 行（备份在同目录 %s）"
              % (result.get("removed", 0), hosts_mod.BACKUP_DIRNAME))
        return OK

    if action == "on":
        ip = sysprobe.resolve_listen_ip(a.ip or None)
        host = a.host or "api.live.prod.thehelldiversgame.com"
        if not a.elevated and not sysprobe.is_admin():
            res = elevation.relaunch_self("hosts", "on", "--ip", ip, "--host", host,
                                          "--elevated")
            if res.get("cancelled"):
                print("已取消：未获得管理员权限，hosts 未改动")
                return FAIL
            if res.get("launched") and res.get("exit_code") == 0:
                print("hosts 已写入：%s → %s" % (ip, host))
                return OK
            print("写入失败：%s" % (res.get("error") or "exit=%s" % res.get("exit_code")))
            return FAIL
        plan = hosts_mod.plan_edit(ip, host)
        result = hosts_mod.apply_edit(plan)
        if not result.get("ok"):
            print("写入失败：%s" % result.get("error"))
            return FAIL
        print("hosts 已写入：%s → %s（游戏这之后只能走本代理）" % (ip, host))
        return OK

    print("未知子命令：%s（可选 status / on / off）" % action)
    return FAIL


def cmd_content_watch(a):
    """新 build 内容侦察：新增物品 / 新增星球效果 / 新增服务端配置（只读）。

    `--live` 免登录直拉四个公共端点（不需要开游戏、也不依赖客户端 build）；
    默认只读运行期已落盘的基线与最近一次 diff。
    """
    from .engine import content_watch as cw

    pulled = None
    if a.items:
        rep = cw.diff_item_files(a.items[0], a.items[1])
    elif a.scan:
        rep = cw.scan_catalog_dumps()
    else:
        if a.live:
            pulled = cw.watch_live(timeout=a.timeout)
        rep = cw.report()
        if pulled is not None:
            rep["live"] = pulled
    if a.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        return OK
    print(cw.format_report(rep, limit=a.limit))
    if pulled is not None:
        if pulled.get("errors"):
            print()
            print("拉取失败：")
            for k, v in pulled["errors"].items():
                print("  %-8s %s" % (k, v))
        else:
            print()
            print("拉取成功：items / status / gwe / config 四路均已比对"
                  "（无变化的路不产生 diff）")
    return OK


def cmd_status(a):
    try:
        _out(_api("/status", url=a.url, token=a.token))
        return OK
    except Exception as e:      # noqa: BLE001
        print("读取引擎状态失败：%r" % (e,))
        return FAIL


def cmd_verify(a):
    try:
        result = _api("/verify", method="POST", body={}, url=a.url, token=a.token)
    except Exception as e:      # noqa: BLE001
        print("验收请求失败：%r" % (e,))
        return FAIL
    _out(result)
    return OK if result.get("ok") else FAIL


def cmd_preview(a):
    """离线预演：把 profile 套到 data/samples 的样本响应上，看会改客户端什么。

    不开游戏、不装证书、不改 hosts —— 纯读文件计算；退出码只表示「profile 能不能读」，
    不表示「会不会生效」（那要看增量与 warnings）。
    """
    if a.profile:
        path = Path(a.profile)
    elif a.name:
        path = cfgmod.profile_path(a.name)
    else:
        print("需要 --profile <路径> 或 --name <profile 名>。现有 profile：")
        for row in cfgmod.list_profiles():
            print("  · %s  (%s)" % (row.get("title") or row.get("name"), row.get("path")))
        return FAIL
    if not path.exists():
        print("profile 不存在：%s" % path)
        return FAIL
    try:
        profile = cfgmod.load_profile_file(path)
    except Exception as e:      # noqa: BLE001
        print("profile 读取失败：%r" % (e,))
        return FAIL
    fixtures = None if a.fixture == "all" else [a.fixture]
    result = preview_mod.preview(profile, samples_dir=(a.samples or None), fixtures=fixtures)
    if a.json:
        _out(result)
    else:
        print(preview_mod.format_text(result))
    return OK


def cmd_save_preview(a):
    """存档预演（G6）：把本机存档套到真实样本上，看不玩游戏会看到什么 / 一局结算会加多少。

    纯读：不联网、不写盘、不读 runtime 之外的运行态（默认读 `_last.json` 指向的档）。
    存档的效果本来要"重启游戏"才可见（客户端结算后不重取 Progression），预演把这个成本省掉。
    """
    result = savepreview_mod.preview(
        save_id=(a.save or None),
        save_file=(a.save_file or None),
        base_dir=(a.fixtures or None),
        mission_names=[a.mission] if a.mission else None)
    if a.json:
        _out(result)
    else:
        print(savepreview_mod.format_text(result))
    return OK


def _engine_version():
    import hd2proxy
    return hd2proxy.__version__


def cmd_save_export(a):
    """自建服存档导出（v0.7.0-alpha.1）：基线 ⊕ 本机账本 → 端点响应文档。

    纯本地：读一份存档 + 一份基线目录，写 `<data-root>/players/<steamId64>/` 与 `index.json`。
    输出是**服务端可直接回放**的响应体（shape 保真：基线深拷贝只改值）。
    """
    try:
        doc, source = savepreview_mod.load_save(save_id=(a.save or None),
                                                save_file=(a.save_file or None))
        result = saveexport_mod.export_player(
            doc,
            baseline_dir=(a.baseline or None),
            data_root=a.data_root,
            version=_engine_version(),
            include_optional=not bool(a.no_optional),
            ledger_file=(a.save_file or None))
    except ValueError as e:
        print("save-export 失败：%s" % e)
        return FAIL
    if a.json:
        _out(result)
    else:
        m = result["manifest"]
        print("已导出（来源存档：%s）" % source)
        print("  数据根：%s" % result["dataRoot"])
        print("  玩家目录：%s/players/%s" % (result["dataRoot"], result["playerKey"]))
        print("  文件：%s" % "、".join(result["files"]))
        print("  manifest：saveId=%s · steamId64=%s · catalogBuild=%s"
              % (m["saveId"], (m["identity"] or {}).get("steamId64"), m["catalogBuild"]))
        print("  counts：exp=%s · 库存行=%s · 统计非零=%s · 结算局数=%s"
              % (m["counts"]["experience"], m["counts"]["inventoryRows"],
                 m["counts"]["statsNonZero"], m["counts"]["missions"]))
        if result["merged"]:
            print("  合并改动：%s" % "、".join("%s +%d" % (k, v) for k, v in result["merged"].items()))
    return OK


def cmd_live(a):
    """拉取当前战况（无需游戏）：Status + GWE，并推荐可点靶星。

    为什么能做：这三个端点在官方 API 上是免登录的公共只读接口（不需要 Steam 票据 / sessionId）；
    直拉到的 GWE 与游戏内经引擎抓到的数据逐字节相同（2026-11-20 实测）。
    host 会被 DoH 解析成真实 IP（绕 hosts），再 SNI 直连，正常校验证书。
    """
    faction = None if (a.faction or "all") == "all" else a.faction
    try:
        snap = live_mod.fetch(war_id=(a.war or None),
                              host=(a.host or live_mod.DEFAULT_HOST),
                              timeout=float(a.timeout or live_mod.DEFAULT_TIMEOUT))
    except live_mod.LiveError as e:
        print("拉取战况失败：%s" % e)
        return FAIL
    rows = live_mod.annotate(live_mod.suggest_targets(
        snap["status"], faction=faction, limit=(a.limit or None)))
    if a.json:
        payload = {"ok": True,
                   "snapshot": {k: snap.get(k) for k in ("schema", "host", "ip", "war_id",
                                                         "fetched_at", "elapsed", "summary")},
                   "targets": rows}
        if a.out:
            payload["saved"] = live_mod.save_snapshot(snap, a.out)
        _out(payload)
        return OK
    print(live_mod.format_text(snap, faction=faction, limit=(a.limit or None)))
    if a.out:
        saved = live_mod.save_snapshot(snap, a.out)
        print("")
        print("已保存快照：%s" % saved["out_dir"])
        for name, path in saved["files"].items():
            print("  · %s  %s" % (name, path))
    return OK


def cmd_gui(a):
    """打开图形界面（Tk）。GUI 只是控制面客户端，关窗不会停引擎。"""
    import tkinter as tk

    from hd2proxy.gui.app import App
    try:
        root = tk.Tk()
    except tk.TclError as e:
        print("无法创建窗口（无图形环境？）：%r" % (e,))
        return FAIL
    profile = Path(a.profile) if a.profile else None
    App(root, profile_path=profile)
    root.mainloop()
    return OK


def cmd_shutdown(a):
    try:
        _out(_api("/shutdown", method="POST", body={}, url=a.url, token=a.token))
        return OK
    except Exception as e:      # noqa: BLE001
        print("请求退出失败：%r" % (e,))
        return FAIL


def cmd_replay_customize(a):
    """只读：查看内存里最近一次 Customize PUT 的摘要（大小/哈希/头名字列表）。

    **不含任何发送能力**：本仓只做抓包/取证，不构造、不重放请求。
    """
    try:
        res = _api("/replay-customize", method="GET", url=a.url, token=a.token)
    except Exception as e:          # noqa: BLE001
        print("读取失败：%r" % (e,))
        return FAIL
    _out(res)
    return OK


# ---------------------------------------------------------------- parser


def build_parser():
    ap = argparse.ArgumentParser(prog="hd2proxy",
                                 description="HD2 本机代理工具箱（M1 CLI）")
    ap.add_argument("--version", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("gui", help="打开图形界面（Tk；控制面客户端）")
    p.add_argument("--profile", default="", help="profile 文件路径（默认 state 目录下的 default）")

    sub.add_parser("info", help="版本与路径")

    p = sub.add_parser("engine", help="起代理引擎（前台；参数转发给引擎）")
    p.add_argument("rest", nargs=argparse.REMAINDER)

    p = sub.add_parser("selftest", help="跑 5 个离线自检")
    p.add_argument("rest", nargs=argparse.REMAINDER)

    p = sub.add_parser("gate", help="跑门禁（语法 + 绝对路径 + 自检）")
    p.add_argument("rest", nargs=argparse.REMAINDER)

    p = sub.add_parser("profiles", help="profile 管理")
    p.add_argument("action", nargs="?", default="list",
                   choices=["list", "show", "new", "path"])
    p.add_argument("name", nargs="?", default="")
    p.add_argument("--force", action="store_true")

    p = sub.add_parser("migrate", help="旧 config.json/runtime 迁移成 profile")
    p.add_argument("--config", default="")
    p.add_argument("--runtime", default="")
    p.add_argument("--out", default="")
    p.add_argument("--name", default="")

    p = sub.add_parser("certs", help="会话证书（ca 模式；默认 2 天，硬上限 7 天）")
    p.add_argument("action", nargs="?", default="status", choices=["status", "renew"])
    p.add_argument("--cert-dir", default="")
    p.add_argument("--host", default=certs.DEFAULT_HOST)
    p.add_argument("--days", type=int, default=certs.MAX_DAYS_DEFAULT,
                   help="有效期天数（默认 %d；显式可到硬上限 %d，超过按 %d 处理）"
                        % (certs.MAX_DAYS_DEFAULT, certs.MAX_DAYS_HARD, certs.MAX_DAYS_HARD))

    p = sub.add_parser("customize-put",
                       help="改装写入（请求侧改写 PUT，写的是服务端存档）：看备份 / 生成还原配置")
    p.add_argument("action", nargs="?", default="show", choices=["show", "restore"])
    p.add_argument("--mix-id", type=int, default=0, help="武器 mixId（restore 必填）")
    p.add_argument("--limit", type=int, default=10, help="show 显示最近几条（默认 10）")
    p.add_argument("--profile", default="", help="restore 时直接把还原配置写进该 profile")
    p.add_argument("--json", action="store_true", help="show 输出结构化 JSON")

    p = sub.add_parser("install", help="安装：hosts 指向本机 + 信任会话证书（需要一次 UAC）")
    p.add_argument("--profile", default="")
    p.add_argument("--host", default="")
    p.add_argument("--listen-ip", default="")
    p.add_argument("--cert-dir", default="")
    p.add_argument("--scope", choices=["LocalMachine", "CurrentUser"], default="")
    p.add_argument("--dry-run", action="store_true", help="只打印计划，不改系统")
    p.add_argument("--plan", default="", help="（内部）提权子进程用的计划文件")
    p.add_argument("--elevated", action="store_true", help="（内部）以管理员身份执行")

    p = sub.add_parser("hosts", help="hosts 劫持开关：status / on / off（只碰我们那一行，不动证书）")
    p.add_argument("hosts_cmd", nargs="?", default="status",
                   choices=["status", "on", "off"], help="status=看状态；off=恢复直连；on=重新劫持")
    p.add_argument("--ip", default="", help="listen_ip（on 用；默认自动挑本机网卡）")
    p.add_argument("--host", default="", help="要劫持的域名（默认 api.live.prod.thehelldiversgame.com）")
    p.add_argument("--elevated", action="store_true", help="内部：已在管理员进程里")

    p = sub.add_parser("uninstall", help="还原：删 hosts 行 + 删证书信任（需要一次 UAC）")
    p.add_argument("--profile", default="")
    p.add_argument("--host", default="")
    p.add_argument("--listen-ip", default="")
    p.add_argument("--cert-dir", default="")
    p.add_argument("--scope", choices=["LocalMachine", "CurrentUser"], default="")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--plan", default="")
    p.add_argument("--elevated", action="store_true")

    p = sub.add_parser("preview", help="离线预演：套 data/samples 看 profile 会改什么（不开游戏）")
    p.add_argument("--profile", default="", help="profile 文件路径")
    p.add_argument("--name", default="", help="state 目录下的 profile 名（与 --profile 二选一）")
    p.add_argument("--fixture", default="all", choices=["all"] + list(preview_mod.FIXTURE_NAMES),
                   help="只跑某一类响应（默认 all）")
    p.add_argument("--samples", default="", help="样本目录（默认 data/samples）")
    p.add_argument("--json", action="store_true", help="输出结构化 JSON（默认人读文本）")

    p = sub.add_parser("save-preview", help="存档预演：把本机存档套到样本上看会改什么（不开游戏）")
    p.add_argument("--save", default="", help="存档 saveId（默认 _last.json 指向的档）")
    p.add_argument("--save-file", default="", help="直接指定存档 JSON 文件")
    p.add_argument("--fixtures", default="", help="存档夹具目录（默认 data/fixtures/saves）")
    p.add_argument("--mission", default="", help="结算样本文件名（默认取第一份）")
    p.add_argument("--json", action="store_true", help="输出结构化 JSON")

    p = sub.add_parser("save-export",
                       help="自建服存档导出：基线 ⊕ 本机账本 → 端点响应文档（自建服可直接加载）")
    p.add_argument("--save", default="", help="存档 saveId（默认 _last.json 指向的档）")
    p.add_argument("--save-file", default="", help="直接指定存档 JSON 文件")
    p.add_argument("--baseline", default="",
                   help="基线目录（端点响应体；默认 data/fixtures/saves/fresh = 空号基线）")
    p.add_argument("--data-root", required=True,
                   help="自建服数据根目录（输出 players/<steamId64>/ 与 index.json）")
    p.add_argument("--no-optional", action="store_true",
                   help="不导出可选端点（默认导出 customize_v2 / stats_profile_war：按玩家数据，缺省会让服务端串档）")
    p.add_argument("--json", action="store_true", help="输出结构化 JSON")

    p = sub.add_parser("live", help="拉取当前战况（无需游戏）：Status + GWE，并推荐可点靶星")
    p.add_argument("--war", type=int, default=0, help="战局号（默认自动取 current/WarId）")
    p.add_argument("--host", default="", help="API 主机（默认官方）")
    p.add_argument("--faction", default="all",
                   choices=["all", "terminid", "automaton", "illuminate", "human"],
                   help="只看某个阵营的推荐靶星（默认全部）")
    p.add_argument("--limit", type=int, default=0, help="最多推荐几个（0=不限）")
    p.add_argument("--out", default="", help="保存快照目录（status.json/gwe.json/meta.json）")
    p.add_argument("--timeout", type=float, default=live_mod.DEFAULT_TIMEOUT,
                   help="单请求超时秒数（默认 %.0f）" % live_mod.DEFAULT_TIMEOUT)
    p.add_argument("--json", action="store_true", help="输出结构化 JSON")

    p = sub.add_parser("replay-customize",
                       help="只读：查看内存里最近一次 Customize PUT 的摘要（不发送、不改写）")
    p.add_argument("--url", default="")
    p.add_argument("--token", default="")

    p = sub.add_parser("content-watch",
                       help="新 build 内容侦察：新增物品 / 星球效果 / 服务端配置（只读）")
    p.add_argument("--live", action="store_true",
                   help="免登录直拉四个公共端点，先更新基线再报告（不需要开游戏）")
    p.add_argument("--scan", action="store_true",
                   help="不用引擎：直接比盘上最近两代 items 目录快照")
    p.add_argument("--items", nargs=2, default=None, metavar=("OLD", "NEW"),
                   help="指定两份已解析 items 目录 JSON（旧 → 新）")
    p.add_argument("--limit", type=int, default=40, help="每类最多列多少条（默认 40）")
    p.add_argument("--timeout", type=float, default=20.0, help="单请求超时秒数")
    p.add_argument("--json", action="store_true", help="输出结构化 JSON")

    for name, helptext in (("status", "读运行中引擎的状态"),
                           ("verify", "三连验收（TLS/CRL/Status）"),
                           ("shutdown", "让引擎优雅退出")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("--url", default="")
        p.add_argument("--token", default="")
    return ap


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # 中文 Windows 控制台默认 GBK：日志/输出里的 ⚠ 等符号会抛 UnicodeEncodeError
    logutil_mod.ensure_utf8_console()
    # engine / selftest / gate 是「转发型」命令：要把后续参数原样交给子命令（引擎/脚本）。
    # 不能靠 argparse 的 REMAINDER —— 它以 `--` 开头的参数会在本轮就被 argparse 当成未知选项
    # 报错（M4 实测：`hd2proxy engine --profile X` 直接 usage error）。
    if argv and argv[0] in ("engine", "selftest", "gate"):
        handler = {"engine": cmd_engine, "selftest": cmd_selftest, "gate": cmd_gate}[argv[0]]
        return handler(argparse.Namespace(cmd=argv[0], rest=argv[1:]))
    if not argv:
        # 双击 exe / 无参数：默认打开 GUI（CLI 用法显式 --help）
        try:
            return cmd_gui(argparse.Namespace(profile=""))
        except Exception as e:      # noqa: BLE001 —— 无图形环境时退回帮助
            print("无法打开图形界面（%r）；CLI 用法见 --help" % (e,))
            build_parser().print_help()
            return FAIL
    if argv[0] in ("-h", "--help"):
        build_parser().print_help()
        return OK
    a = build_parser().parse_args(argv)
    if a.version:
        import hd2proxy
        print(hd2proxy.__version__)
        return OK
    if not a.cmd:
        build_parser().print_help()
        return 2
    handler = {
        "info": cmd_info, "engine": cmd_engine, "selftest": cmd_selftest,
        "gate": cmd_gate, "profiles": cmd_profiles, "migrate": cmd_migrate,
        "certs": cmd_certs, "install": cmd_install, "uninstall": cmd_uninstall,
        "hosts": cmd_hosts, "customize-put": cmd_customize_put,
        "status": cmd_status, "verify": cmd_verify, "shutdown": cmd_shutdown,
        "replay-customize": cmd_replay_customize,
        "content-watch": cmd_content_watch,
        "gui": cmd_gui, "preview": cmd_preview, "save-preview": cmd_save_preview,
        "save-export": cmd_save_export, "live": cmd_live,
    }[a.cmd]
    return handler(a)


if __name__ == "__main__":
    sys.exit(main())
