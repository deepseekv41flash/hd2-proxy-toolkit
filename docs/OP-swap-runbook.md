# 换包 runbook（staging → current）

> 触发条件：**内存侧实验收敛（成功或彻底否掉）+ 用户退到桌面**。
> 在此之前**不要**换包、不要重启引擎（重启会重新劫持 TLS，游戏重进依赖它稳定）。

## 0. 现状（2026-12-05 20:35 起）

| 项 | 值 |
|---|---|
| 正在运行 | `D:\mod\release-test\current\hd2proxy\hd2proxy.exe engine --cert-dir C:\Users\Admin\AppData\Local\HD2ProxyStudio\certs --profile C:\Users\Admin\AppData\Local\HD2ProxyStudio\profiles\default.json` |
| 版本 | `0.11.0-alpha.3`（11-27 构建，冻结） |
| staging | `D:\mod\release-test\staging-v0.12.0-alpha.3\hd2proxy\`（版本 `0.12.0-alpha.3`，commit `7c78fc4`） |
| 证书 | `notAfter = 2026-12-12T10:26:33Z`（换包不重签） |

## 1. 换包步骤

```powershell
# ① 停引擎（别用 kill；走 CLI 优雅退出，避免证书/存档状态半截）
D:\mod\release-test\current\hd2proxy\hd2proxy.exe shutdown

# ② 备份当前包（可回滚）
Move-Item D:\mod\release-test\current\hd2proxy \
          D:\mod\release-test\archive\hd2proxy-v0.11.0-alpha.3-<日期>

# ③ 放新包（staging 是 zip 解压结构：staging-v0.12.0-alpha.3\hd2proxy\）
Copy-Item -Recurse D:\mod\release-test\staging-v0.12.0-alpha.3\hd2proxy \
                D:\mod\release-test\current\hd2proxy

# ④ 启动引擎（与当前命令行一致）
D:\mod\release-test\current\hd2proxy\hd2proxy.exe engine --cert-dir C:\Users\Admin\AppData\Local\HD2ProxyStudio\certs --profile C:\Users\Admin\AppData\Local\HD2ProxyStudio\profiles\default.json
```

## 2. 自动验收（3 项绿检的脚本版）

```powershell
cd D:\mod\work\hd2-proxy-toolkit
python tools\verify_after_swap.py            # 期望：全 PASS（5b 可能 WARN）
```

检查项：①包/运行版本 = `0.12.0-alpha.3` ②`/health`+`/config` 通 ③启动审计两行（侧/PUT）
④一键解锁五连（运行期目录/库存改装条目/INV REWRITE/改装响应条目/战团 603）
⑤新能力落盘（`runtime\items_catalog\items_*.json`；`customize_dump` 为 WARN）⑥证书剩余 >0

> 说明：换包**前**跑这个脚本，1/2/3/5a 会 FAIL —— 这是**预期**（旧包确实没这两行审计、也没运行时目录落盘）。

## 3. 回滚

```powershell
D:\mod\release-test\current\hd2proxy\hd2proxy.exe shutdown
Move-Item D:\mod\release-test\current\hd2proxy D:\mod\release-test\archive\hd2proxy-v0.12.0-alpha.3-broken
Move-Item D:\mod\release-test\archive\hd2proxy-v0.11.0-alpha.3-<日期> D:\mod\release-test\current\hd2proxy
```

## 4. 不要碰的东西

- `hosts`、`certs`（证书到 12-12 有效）、`profiles\default.json`、`customizePut` 开关；
- 换包只替换 `current\hd2proxy\` 这一个目录，**不要**动 `HD2ProxyStudio` 下的 runtime/captures/logs（取证资产）。

## 5. 换包结果（2026-12-05 22:30 已完成）

- `current` = **`0.12.1-alpha.1`**，引擎 pid 22776；旧包在 `archive\hd2proxy-v0.11.0-alpha.3-20261205\`。
- `tools/verify_after_swap.py --expect-version 0.12.1-alpha.1` → **PASS 7 / WARN 0 / FAIL 0**（含 unlock 注入五连）。
- **新能力已生效，后续取"实发 body"不再需要 capture**：
  * `runtime\items_catalog\items_<ts>_<sha8>.json|.raw`（每次 items 目录首拉落盘，sha256 去重）；
  * `runtime\customize_dump\customize_<ts>_+N.json`（**改写后实际发给客户端**的改装响应体）；
  * `CUSTOMIZE PUT headers: 名字:长度:sha8` 日志行（签名/时间戳头观测，不含原值）；
  * `hd2proxy replay-customize`（**只读**：查看内存里最近一次 PUT 的摘要；v0.12.1-alpha.2 起无发送能力）。
- 首个实测样本：items 落盘 sha=`376a6a77`，与 11-29 那份 capture **逐字节相同** ⇒ 运行时目录来源问题闭环。
