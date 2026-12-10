"""总览页：运行状态 / 证书 / 改写计数 / 抓包 + 主要动作 + 最近改写事件。"""

import time
import tkinter as tk

from .. import theme
from ..app import _TextDialog
from . import Page


def apply_passthrough(profile, enabled):
    """把「切换直通」的结果写回 profile（只改内存）。

    为什么必须写回：切换直通走控制面 `/passthrough`，只影响**运行中的引擎**；profile 里
    还记着旧值。用户切到「改写」后再点「应用配置」，就会按 profile 把直通恢复 —— 实测
    很容易被当成「开关失灵」✓ 这里补一条：切完即记入 profile 并标记未保存。
    """
    proxy = profile.get("proxy")
    if not isinstance(proxy, dict):
        proxy = {}
        profile["proxy"] = proxy
    proxy["passthrough"] = bool(enabled)
    return profile


class OverviewPage(Page):
    title = "总览"

    def build(self):
        self.header("总览", "启动引擎 → 游戏里切一次星球即可生效；配置改动点「应用配置」热更新")

        # ---- 动作按钮（两行，避免窄窗裁切） ------------------------------
        bar = tk.Frame(self, bg=theme.BG)
        bar.pack(fill="x", padx=22, pady=(0, 10))
        row1 = tk.Frame(bar, bg=theme.BG)
        row1.pack(fill="x", pady=(0, 6))
        row2 = tk.Frame(bar, bg=theme.BG)
        row2.pack(fill="x")
        theme.button(row1, "启动引擎", command=self.app.start_engine, primary=True).pack(
            side="left", padx=(0, 8))
        theme.button(row1, "停止引擎", command=self.app.stop_engine).pack(side="left", padx=(0, 8))
        self.passthrough_btn = theme.button(row1, "切换直通", command=self._toggle_passthrough)
        self.passthrough_btn.pack(side="left", padx=(0, 8))
        theme.button(row1, "验证三连", command=self.app.verify).pack(side="left", padx=(0, 8))
        theme.button(row2, "签发 / 续期证书", command=self._renew_cert).pack(
            side="left", padx=(0, 8))
        # 真安装（改 hosts + 信任证书，一次 UAC）。以前 GUI 只有 dry-run，
        # 于是「续期后换了新 CA 却没法在界面里重新导入信任」→ 游戏 TLS 握手被拒，
        # 用户只看到「与服务器通讯时出错」。这里补上真实入口。
        theme.button(row2, "安装 / 修复（UAC）", command=self._install_real).pack(
            side="left", padx=(0, 8))
        theme.button(row2, "安装计划（dry-run）", command=self.app.install_dry).pack(
            side="left", padx=(0, 8))
        theme.button(row2, "还原计划（dry-run）", command=self.app.uninstall_dry).pack(
            side="left", padx=(0, 8))
        # hosts 开关（2026-11-26）：mod/研究线不开代理时，必须能把 hosts 还原成直连，
        # 否则引擎没起就没人监听 100.67.88.219:443，游戏直接连不上。**不碰证书信任**。
        theme.button(row2, "恢复直连（hosts）", command=self.app.hosts_off,
                     danger=True).pack(side="left", padx=(0, 8))
        theme.button(row2, "重新劫持（hosts）", command=self.app.hosts_on).pack(
            side="left", padx=(0, 8))
        theme.button(row2, "打开日志", command=self._open_log).pack(side="left", padx=(0, 8))
        theme.button(row2, "系统自检", command=self._selfcheck).pack(side="left")

        self._status_warnings = []
        self.hosts_lbl = tk.Label(self, text="hosts：检查中…", bg=theme.BG, fg=theme.DIM,
                                  font=theme.F_S, anchor="w")
        self.hosts_lbl.pack(fill="x", padx=22, pady=(0, 6))

        # ---- 状态卡 ----------------------------------------------------
        cards = tk.Frame(self, bg=theme.BG)
        cards.pack(fill="x", padx=22)
        for i in range(4):
            cards.columnconfigure(i, weight=1, uniform="c")
        self.card_engine = theme.card(cards, "运行状态", "未运行", "尚未启动引擎")
        self.card_engine[0].grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        self.card_cert = theme.card(cards, "证书有效期", "—", "会话证书 ca 模式（默认 2 天，上限 7 天）",
                                    accent=theme.GOLD)
        self.card_cert[0].grid(row=0, column=1, sticky="nsew", padx=10)
        self.card_stats = theme.card(cards, "本次改写", "0", "Status / 目录 / 库存")
        self.card_stats[0].grid(row=0, column=2, sticky="nsew", padx=10)
        self.card_capture = theme.card(cards, "抓包", "关", "白名单路径 · 只读落盘",
                                       accent=theme.MUTED)
        self.card_capture[0].grid(row=0, column=3, sticky="nsew", padx=(10, 0))

        # ---- 现场检查（端口 / hosts / 证书 / 游戏；有问题才显示） ----------
        self.warn_lbl = tk.Label(self, text="", bg="#2a1f1f", fg=theme.RED,
                                 font=theme.F_S, justify="left", anchor="w",
                                 wraplength=1080, padx=12, pady=6)
        self._warn_shown = False
        self._snapshot = None
        self._evaluation = None
        self._diag_at = 0.0                 # 上次现场检查时间（节流用）

        # ---- 事件表 ----------------------------------------------------
        head = tk.Frame(self, bg=theme.BG)
        head.pack(fill="x", padx=22, pady=(16, 6))
        tk.Label(head, text="最近改写事件", bg=theme.BG, fg=theme.FG,
                 font=theme.F_H).pack(side="left")
        tk.Label(head, text="  来自引擎事件环（最多 200 条）", bg=theme.BG,
                 fg=theme.DIM, font=theme.F_S).pack(side="left")
        wrap, self.events = theme.table(
            self, [("时间", 140), ("钩子", 130), ("内容", 640)], height=9)
        wrap.pack(fill="both", expand=True, padx=22, pady=(0, 10))

        hint = tk.Frame(self, bg=theme.BG)
        hint.pack(fill="x", padx=22, pady=(0, 16))
        tk.Label(hint, text="提示：直通模式下不改写；验证三连 = TLS 握手 / CRL / Status 回执。"
                            "「安装 / 修复（UAC）」会真改 hosts 与证书信任；计划按钮只展示将改什么。",
                 bg=theme.BG, fg=theme.DIM, font=theme.F_S, justify="left",
                 wraplength=1000).pack(anchor="w")

    # ---- 状态刷新 ------------------------------------------------------
    def on_status(self, status):
        self._status_warnings = list((status or {}).get("warnings") or [])
        if not status:
            self.card_engine[1].configure(text="未运行", fg=theme.MUTED)
            self.card_engine[2].configure(text="点「启动引擎」开始 · 关闭 GUI 不影响引擎")
            self.card_cert[1].configure(text="—", fg=theme.GOLD)
            self.card_stats[1].configure(text="0")
            self.card_capture[1].configure(text="关", fg=theme.MUTED)
            theme.fill_table(self.events, [])
            self._render_hosts_line(self._snapshot, self._evaluation)
            return
        mode = "直通" if status.get("mode") == "passthrough" else "改写"
        self.card_engine[1].configure(text=mode, fg=theme.FG if mode == "改写" else theme.GOLD)
        self.card_engine[2].configure(
            text="监听 %s:%s · 控制面 %s" % (status.get("listen_ip"), status.get("port"),
                                            status.get("control_port")))
        cert = status.get("cert") or {}
        hours = cert.get("remaining_hours")
        if cert.get("usable"):
            self.card_cert[1].configure(text="剩 %.1f 小时" % (hours or 0), fg=theme.GOLD)
            self.card_cert[2].configure(text="至 %s · 指纹 %s"
                                        % (cert.get("not_after", "?")[:16],
                                           (cert.get("thumbprint") or "")[:12]))
        else:
            self.card_cert[1].configure(text="不可用", fg=theme.RED)
            self.card_cert[2].configure(text="；".join(cert.get("warnings") or [])[:120])
        stats = status.get("stats") or {}
        self.card_stats[1].configure(text=str(stats.get("rewrite", 0)))
        self.card_stats[2].configure(text="请求 %s · 改写 %s · 拒绝 %s"
                                     % (stats.get("req", 0), stats.get("rewrite", 0),
                                        stats.get("deny", 0)))
        cap = status.get("capture") or {}
        on = bool(cap.get("enabled"))
        self.card_capture[1].configure(text="开" if on else "关",
                                       fg=theme.GREEN if on else theme.MUTED)
        self.card_capture[2].configure(
            text=("落盘目录 %s" % cap.get("dir")) if on else "在「抓包与日志」页开启")
        rows = []
        for ev in reversed(status.get("rewrites") or []):
            rows.append((ev.get("ts", "")[-8:], ev.get("kind", ""), ev.get("detail", "")))
        theme.fill_table(self.events, rows)
        # 引擎启停会改变 hosts 行该说的话（"连不上" vs "代理生效中"），这里跟着刷
        self._render_hosts_line(self._snapshot, self._evaluation)

    def refresh(self):
        self.on_status(self.app.last_status)
        self._refresh_diag()

    # ---- 现场检查 / 系统自检 -------------------------------------------
    def _refresh_diag(self):
        """端口 / hosts / 证书 / 游戏进程检查（只在显示页面/配置变更时跑，不进 0.6s 轮询）。

        节流 ≥2.5 秒：切页、切标签页都会走 ``refresh``，而现场检查要扫端口/hosts/证书，
        每次都重算会让「切到总览」明显卡一下。2.5 秒内的旧结果完全够用；
        真正要「此刻」状态时点「系统自检」（它强制清缓存重算）。
        """
        now = time.monotonic()
        if now - self._diag_at < 2.5:
            return
        self._diag_at = now
        try:
            from ...engine import diagnostics
            snapshot = diagnostics.collect(self.app.profile, cert_dir=self.app.cert_dir())
            evaluation = diagnostics.evaluate(snapshot)
        except Exception:                       # noqa: BLE001 - 探测失败不影响主界面
            self._snapshot, self._evaluation = None, None
            return
        self._snapshot, self._evaluation = snapshot, evaluation
        self._render_hosts_line(snapshot, evaluation)
        items = [w for w in evaluation.get("warnings") or []
                 if w["level"] in ("error", "warn")]
        if not items:
            if self._warn_shown:
                self.warn_lbl.pack_forget()
                self._warn_shown = False
            return
        has_error = any(w["level"] == "error" for w in items)
        text = "现场检查：" + " ｜ ".join(w["text"] for w in items[:3])
        if len(items) > 3:
            text += " ｜ …共 %d 项（点「系统自检」看全部）" % len(items)
        self.warn_lbl.configure(text=text,
                                fg=theme.RED if has_error else theme.GOLD,
                                bg="#2a1f1f" if has_error else "#2a2718")
        if not self._warn_shown:
            self.warn_lbl.pack(fill="x", padx=22, pady=(10, 0), before=self.events.master)
            self._warn_shown = True

    def _engine_running(self):
        """引擎是否在跑 —— 以 `client.running()` 为准（2026-11-26 实机 bug：

        `status["mode"]` 在改写模式下是**缺省/None**，拿它判会得出"引擎未运行"，
        于是底栏显示"引擎运行中"、hosts 行却报"未运行"，自相矛盾。
        """
        try:
            if self.app.client.running():
                return True
        except Exception:                       # noqa: BLE001 - 客户端缺方法时退回状态
            pass
        return bool(self.app.last_status)

    def _render_hosts_line(self, snapshot, evaluation):
        """一行说清 hosts 现在指哪、以及"引擎没开就连不上"这个坑。

        2026-12-11 事故后加：**引擎自己的告警优先显示**。因为「证书未受信任」和
        「系统代理绕过 hosts」这两种情况都会让 hosts 行看起来一切正常，而流量根本没进来 ——
        用户只能看到游戏报 HTTP 错误，无从判断。
        """
        warns = getattr(self, "_status_warnings", None) or []
        if warns:
            self.hosts_lbl.configure(text="⚠ " + warns[0][:160], fg=theme.RED)
            return
        h = (snapshot or {}).get("hosts") or {}
        state = h.get("state")
        running = self._engine_running()
        if state == "ok":
            if running:
                self.hosts_lbl.configure(
                    text="hosts：→ %s（代理生效中；关掉引擎前请点「恢复直连」）" % h.get("ip"),
                    fg=theme.GREEN)
            else:
                self.hosts_lbl.configure(
                    text="hosts：→ %s 但引擎未运行 ⇒ 游戏会连不上；点「恢复直连（hosts）」"
                         % h.get("ip"), fg=theme.RED)
        elif state == "missing":
            self.hosts_lbl.configure(
                text="hosts：未劫持（游戏直连官方服；要用代理点「重新劫持（hosts）」）",
                fg=theme.MUTED)
        elif state == "commented":
            self.hosts_lbl.configure(
                text="hosts：那一行被注释了%s ⇒ 游戏不走代理；要代理请重新劫持"
                     % (("（%s）" % h.get("comment_prefix")) if h.get("comment_prefix") else ""),
                fg=theme.GOLD)
        elif state == "wrong-ip":
            self.hosts_lbl.configure(
                text="hosts：→ %s，与监听 IP %s 不一致；点「重新劫持（hosts）」修正"
                     % (h.get("ip"), h.get("expected_ip")), fg=theme.GOLD)
        else:
            self.hosts_lbl.configure(text="hosts：未知状态", fg=theme.DIM)

    def _selfcheck(self):
        """系统自检：**强制**清缓存重算（用户点它就是要「此刻」的准确状态）。"""
        from ...engine import diagnostics, sysprobe
        sysprobe.clear_caches()
        self._diag_at = time.monotonic()
        snapshot = diagnostics.collect(self.app.profile, cert_dir=self.app.cert_dir())
        evaluation = diagnostics.evaluate(snapshot)
        self._snapshot, self._evaluation = snapshot, evaluation
        self.app.show_text("系统自检", diagnostics.format_text(snapshot, evaluation))

    # ---- 动作 ----------------------------------------------------------
    def _toggle_passthrough(self):
        if not self.app.client.running():
            self.app.toast("引擎未运行", error=True)
            return
        current = (self.app.last_status or {}).get("mode")
        want = current != "passthrough"

        def done(result):
            if isinstance(result, Exception):
                self.app.toast("切换失败：%r" % (result,), error=True)
                return
            # 同步写回内存 profile：否则接着点「应用配置」会按旧 profile 把直通恢复（实测易误解）
            apply_passthrough(self.app.profile, want)
            self.app.mark_dirty()
            self.app.toast("已切到%s（已记入 profile，点「保存配置」可持久化）"
                           % ("直通（不改写）" if want else "改写模式"))

        self.app.run_bg(lambda: self.app.client.set_passthrough(want), done,
                        busy="切换模式…")

    def _renew_cert(self):
        prof = self.app.profile
        args = ["certs", "renew", "--cert-dir", str(self.app.cert_dir()),
                "--days", str(prof["cert"]["days"])]

        def done(result):
            if isinstance(result, Exception):
                self.app.toast("签发失败：%r" % (result,), error=True)
                return
            code, out = result
            self.app.toast("证书签发%s" % ("成功" if code == 0 else "失败"), error=code != 0)
            _TextDialog(self.winfo_toplevel(), "证书签发", out)
            if code == 0:
                # 续期会换掉会话 CA：不同步重装信任，游戏握手会被拒（Error 60）
                self._offer_install_trust()

        self.app.run_bg(lambda: self.app.client.run_cli(args), done, busy="签发证书…")

    def _offer_install_trust(self):
        """续期换了 CA 之后：检测新 CA 是否已进根存储，没进就引导导入（一次 UAC）。"""
        from tkinter import messagebox

        from ...engine import certs
        try:
            status = certs.cert_status(self.app.cert_dir(), check_trust=True)
        except Exception:                        # noqa: BLE001 - 自检失败不打断流程
            return
        if not status.get("exists") or status.get("trusted") is not False:
            return
        if not messagebox.askyesno(
                "新证书还没安装信任",
                "刚才续期换了一张新的会话 CA，但它还不在受信任根存储里。\n"
                "这样启动游戏会报「与服务器通讯时出错」（Error 60 / Status -1）。\n\n"
                "现在导入信任吗？（需要一次 UAC）",
                parent=self.winfo_toplevel()):
            self.app.toast("已跳过信任导入：游戏会连不上，稍后可点「安装 / 修复（UAC）」",
                           error=True)
            return
        self._install_real(confirm=False)

    def _install_real(self, confirm: bool = True):
        """真安装：hosts 指向本机 + 信任当前会话证书（一次 UAC）。

        ``confirm=False``：调用方（续期后的引导）已经问过一次，不要连问两遍。
        """
        from tkinter import messagebox

        if confirm and not messagebox.askyesno(
                "安装 / 修复",
                "将把游戏域名指向本机，并把当前会话证书导入受信任根存储。\n"
                "需要一次 UAC 确认。继续吗？",
                parent=self.winfo_toplevel()):
            return

        args = ["install", "--profile", str(self.app.profile_path),
                "--cert-dir", str(self.app.cert_dir())]

        def done(result):
            if isinstance(result, Exception):
                self.app.toast("安装失败：%r" % (result,), error=True)
                return
            code, out = result
            self.app.toast("安装 / 修复%s" % ("完成" if code == 0 else "失败"),
                           error=code != 0)
            _TextDialog(self.winfo_toplevel(), "安装 / 修复", out)
            # 信任缓存要清掉，否则刚导入的证书在 3 秒内仍显示「未受信」
            from ...engine import sysprobe
            sysprobe.clear_caches()
            self._diag_at = 0.0
            self._refresh_diag()

        self.app.run_bg(lambda: self.app.client.run_cli(args), done, busy="安装 / 修复…")

    def _open_log(self):
        from ..openutil import open_path
        from ...engine import paths
        open_path(paths.PROXY_LOG, self.app.toast, label="日志文件")
