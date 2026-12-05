# 三个 mgr 条目 + LAS-22 / 正对照 三问三答（2026-12-05）

> 纯离线：运行时 items 目录（3108 行）+ 注入前 inventory（970 行）+ 离线 replay 注入后 inventory。
> 只读，不动 hosts / profile / `customizePut` / `release-test`。

## 0. 先纠一个会让实验跑错的点：**hex 与 dec 不一致**

| 标注 | 十六进制 | hex→dec | 你给的 dec | 状态 |
|---|---|---|---|---|
| mgr[42] | `0xC7596DC3` | **3344526787** | 3343985091 | ✗ 不一致 |
| mgr[43] | `0x464E4078` | **1179533432** | 1179557496 | ✗ 不一致 |
| mgr[44] | `0xCF5BB183` | **3478892931** | 3478671747 | ✗ 不一致 |
| LAS-22 | `0x7DE53646` | 2112173638 | 2112173638 | ✓ |
| 正对照 | `0xF47A207A` | 4101644410 | 4101644410 | ✓ |

**你给的三个十进制在三个数据源里全部查不到**（items 目录 3108 行、注入前 inventory 970 行、
customize/v2 74 条都无命中）；按 hex 换算的三个 id **全部命中**。
⇒ 下面一律用 **hex 换算值**，请把实施线那边的 dec 列也一起修正（否则核对的是三把不存在的武器）。

## 1. 三问三答（hex 口径）

| mixId | 名称(不可靠，见 §3) | ① items 目录 | 附件子项数 | ② 注入前 inventory | ③ 注入后 inventory | customize 记录 |
|---|---|---|---|---|---|---|
| `0xC7596DC3` 3344526787 | Assault Rifle | **在**（cat 1） | **0** | `amount:1, isDiscovered:false` | 同左（未被改动） | **无** |
| `0x464E4078` 1179533432 | SMG | **在**（cat 1） | **0** | `amount:1, isDiscovered:false` | 同左 | **有，3 组 preset** |
| `0xCF5BB183` 3478892931 | Accelerator Rifle | **在**（cat 1） | **0** | `amount:1, isDiscovered:false` | 同左 | **有，3 组 preset** |
| `0x7DE53646` 2112173638 | （LAS-22 基线） | 在（cat 1） | **29** | **不在** | `{"mixId":2112173638,"amount":1,"isDiscovered":false}`（unlock 补的） | 有，1 组 |
| `0xF47A207A` 4101644410 | （正对照，可编辑） | 在（cat 1） | **23** | `amount:1, isDiscovered:false` | 同左 | 有，1 组 |

字段原文（items 行，全部字段）：

```
0xC7596DC3 {"itemId":3344526787,"mixId":3344526787,"isConsumable":false,"requiredLevel":0,
            "progressionCategory":1,"tags":[],"requiredItems":[],"buyPrice":[{"mixId":3481751602,"amount":615,"flags":0}],"sellPrice":[]}
0x464E4078 {"itemId":1179533432,"mixId":1179533432,...,"tags":[],...,"buyPrice":[{"...amount":615,...}]}
0xCF5BB183 {"itemId":3478892931,"mixId":3478892931,...,"tags":[],...,"buyPrice":[{"...amount":615,...}]}
0x7DE53646 {"itemId":2112173638,"mixId":2112173638,...,"tags":[3047824061],...,"buyPrice":[]}
0xF47A207A {"itemId":4101644410,"mixId":4101644410,...,"tags":[],...,"buyPrice":[{"...amount":400,...}]}
```

## 2. 对"让用户去军械库核对这三把"的判断

**结论：有判别力，但有强混淆 —— 建议先不要跑这一趟。**

- ✅ 它们**不在** LAS-22 那一桶：三把都**在 items 目录里**、且**注入前就真拥有**（`amount:1`），
  LAS-22 是"目录里有、但真没拥有（条目是我们 unlock 补的）"。
- ⚠ **强混淆 A：`附件子项数 = 0`**（LAS-22 29、对照 23）。按引擎自己的判据
  （`unlock_all.customizable_weapons()`：出现在 `parentId` 里的武器才算可改装），
  这三把**没有附件子项** ⇒ 军械库里它们很可能本来就"没有可选附件"，
  看到的"锁"无法区分是"缺 upgrade 组"还是"没有附件选项"。
- ⚠ **强混淆 B：`0x464E4078` / `0xCF5BB183` 各有 3 组 preset**（`index 0/1/2` 内容相同），
  说明**用户以前就是能改它们的** ⇒ "缺 upgrade 组"至少在历史某刻没有阻断改装；
  拿它们去验证"缺组⇒不能改"的因果，先验就不利。
- ⚠ **混淆 C：名字是通用占位名**（"Assault Rifle" / "SMG" / "Accelerator Rifle"，
  `name_source=loadout-entry`），不像 `Sai`/`Shear` 这种具体武器名 ⇒ 它们可能是**类别占位条目**，
  军械库里未必以"可核对的武器"形式出现。

⇒ 若要一条干净的 UI 判别，条件应是：**真拥有 + 有附件子项（>0）+ 缺 upgrade 组**。
三把里没有一把同时满足。**建议改成"在 58 个组里挑一把 owned & 有子项但缺组的武器"**，
或直接做成"补组的单变量注入实验"，而不是让用户去做混淆核对。

## 3. LAS-22 注入后整行（上一条待补，一并给）

```
注入前（服务端原始）: 不存在
注入后（客户端收到）: {"mixId":2112173638,"amount":1,"isDiscovered":false}
```

- `items[]` 里**只有三个键**：`mixId` / `amount` / `isDiscovered`；
  **没有** `purchased` / `owned` / `isOwned` / `unlocked` 这类键（全 970/3104 行都没有）。
- 注入后的 LAS-22 行与正对照 `4101644410` 的行**逐字段相同**（除 mixId 外无差异）。
- ⇒ **如果客户端只按 `inventory.items[]` 成员 + amount 判"拥有"，那 LAS-22 已经是"已拥有"，
  这条假设当场死掉**（正如你预判）。但"拥有关系"若在存档/账号层（我们没读到），仍算未排除 —— 按你的意见降级而非划掉。
- ⚠ 该结论基于 Nov 29 那份原始 inventory 的 replay；今天实际 `INV REWRITE +3099` 用的原始行数不同，
  但注入行形状由 `unlock_all.inject_inventory()` 写死（永远 `amount:1` + `isDiscovered:false`）⇒ 形状结论不受影响。

## 4. 上一轮欠的两条

**① 冻结包与源码差多少 —— 17 个 commit（tag `v0.11.0-alpha.3` 11-27 01:29 → HEAD `4998b0f`）**

关键缺失（都**没有**在跑着的包里）：

| commit | 内容 | 影响 |
|---|---|---|
| `da7fbb5` | 响应侧改装改写支持「记录存在但预设为空」 | **LAS-22 正是这种形态** ⇒ 用当前包做注入实验会**静默无效**（假阴性） |
| `4904821` | 改写后响应体落盘 `_dump_customize_body` | 所以今天拿不到实发 body |
| `776c70e` / `ca2a748` / `e665dee` | 请求侧 Customize PUT 改写 + 空预设硬断言 + 多槽修复 | 整套 `customizePut` 能力都不在包里 |
| `4998b0f` | 运行时 items 目录落盘 | 观测能力 |

反过来：**`unlock_all.py` 自 11-27 起没有任何提交** ⇒ 一键解锁的注入行为是"旧包=新源码"，这部分结论有效。

**判断：要换包，且必须在任何进一步 LAS-22 注入实验之前换。**
- 重建/换包**本身不打断**游戏（只是替换目录文件），但**重启引擎会中断当前这一局**——
  现有 TLS 连接会断，游戏需要退回桌面重开。建议在用户退出到桌面时做。
- 证书已自动续期：`notAfter = 2026-12-12T10:26:33Z`（20:31 启动时续的），换包不涉及证书动作。

**② `376a6a77_api_Progression_items.json` 时间戳 —— 不是今天**

```
mtime = 2026-11-29 19:58:31 +0800
index = 20261129T115831Z  /api/Progression/items  575933 B
```
⇒ 我之前"今天那份 = Nov 29 那份"确实**只有 3108 行数一致**这一项证据，你的怀疑成立。
（今天 capture 只落了 3 条 `/api/Progression`，items/customize/inventory 都没有新文件。）
