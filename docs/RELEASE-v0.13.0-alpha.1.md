# v0.13.0-alpha.1 — 新 build 内容侦察（新增物品 / 星球效果 / 服务端配置，免游戏）

> **状态：已发布（GitHub prerelease，2026-12-08）。** 发布前置 = CI 绿 + 协调线签字，两者均满足。
>
> 本版**不加任何"能改游戏"的能力**，只加"看得到"：换 build 后能立刻回答
> 「服务端有没有上新东西」，并且**不开游戏**也能问。

## ① 新能力：`content-watch`

```bash
python -m hd2proxy content-watch --live     # 免游戏直拉四个公共端点 → 更新基线 → 出报告
python -m hd2proxy content-watch            # 只看已落盘基线与最近一次 diff
python -m hd2proxy content-watch --scan     # 比盘上最近两代 items 目录快照
python -m hd2proxy content-watch --items 旧.json 新.json
python -m hd2proxy content-watch --json
```

控制面新增只读 `GET /content-watch`（基线与最近 diff，不含账号/库存）。

四路监控（全部只读，不改写流量）：

| kind | 端点 | 判"新"的依据 |
|---|---|---|
| `items` | `/api/Progression/items` | 按 **mixId** diff（新增/消失/字段变化） |
| `status` | `Status.planetActiveEffects` | 星球效果 id 集合 + 逐星球增删 |
| `gwe` | `GalacticWarEffects` | 效果定义行按 `id` diff |
| `config` | `Configuration/GameClient` | section + `id32` 的特性开关 diff |

## ② 为什么需要（2026-12-08 实测出来的三个缺口）

- **物品**：目录运行时早就全量落盘（`runtime/items_catalog/`），但没人算"哪些行是新的"。
  实测 12-07→12-08 目录 3108 → 3109 行（新增 `itemId=1091031176` 外观 cat3），当时**没有任何提示**。
- **星球效果**：`planetActiveEffects` 只用来改写、**从不落盘**；离线 `effects.json` 冻结在 312 条，
  而线上 GWE 有 317 条（离线表缺 `1432`–`1436` 五个 id）。
- **服务端配置**：`Configuration/GameClient` 从来没存过 —— 而 2026-12-08 换 build 时，
  **它恰恰是服务端唯一变化的东西**（见 ④）。

## ③ 免游戏：四个端点都是公共只读

实测（2026-12-08）：直拉 `/api/Progression/items` 得到 3109 行，与游戏内经过代理抓到的响应
**规范化后完全相同**；`Configuration/GameClient` 同样完全相同；Status / GWE 也是免登录。
只有 `/api/SeasonPass` 这类需要登录态。

⇒ 服务端一上新，下次 `--live` 就能看到，**不需要开游戏、也不等客户端 build 变化**。

## ④ 本次实测记录（新 build 26926980，更新前 26568081）

- 抓包完整：一次首屏 39 个端点全部落盘（items 576 KB、Status 55 KB、GWE、SeasonPass、MtxStore…）。
- 服务端目录**一个字节没变**：items 3109 行逐行相同；Status 88 星 / 61 个 effect id +0/-0；
  SeasonPass（26 战团）/ ItemPackages / ProgressionPackages / levelspec 与 **11-20** 抓包逐字节相同。
- **唯一变化**：`Configuration/GameClient` ——
  `featureConfiguration` 22→23（新增 `id32=3476400524`，enabled，probability=100）、
  `onlineOverrideConfiguration` 94→97（`3476400524` 自身 + 两条子项 `2225983457`/`2005013140`）。
  这三个 id 在离线目录与运行时目录里都查不到 ⇒ 是**特性开关**，不是物品行。

**解读**：本次更新新增的武器/战备是**客户端侧**内容（社区 datamine 来自客户端表/资源），
服务端目录还没下发；等新战团放行时 `items` 会变，`content-watch` 会报出来。

## ⑤ 一个必须记住的判读坑

`itemId` **不唯一**：附件共享 optionId（实测同一 `itemId` 最多出现 39 行）。
必须按 `mixId` 建键 —— 按 `itemId` 会把 3109 行折叠成 1863 行（正控当场抓到，已修）。
首次抓取只建基线，不把全部行报成"新增"。

## ⑥ 边界

- 只读：不发送自定义请求、不改写响应、不落账号/库存字段。
- 不含签名算法/密钥/UA 推导（本仓红线）；物品与效果的**名字**属研究线产物，本仓只留空位。
- 名字来源冻结在 2026-11-18，新行显示"离线目录无"是正常现象。

## ⑦ 升级提示

- 引擎重启后自动生效（`observe_response` 挂在响应旁路，改写/透传模式都观测）。
- 首次启动只建基线；要判"新 build 新增"，**换 build 前先跑一次 `--live`**。
