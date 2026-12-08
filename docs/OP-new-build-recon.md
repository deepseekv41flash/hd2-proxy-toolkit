# 新 build 内容侦察（items / 星球效果 / 服务端配置）

> 用途：**换 build 后快速回答「服务端有没有上新东西」**——新增物品行、新增星球效果、
> 新增特性开关。全部只读：只解析响应与公共端点，不改写流量、不构造请求。
>
> 设计口径：**观测 ≠ 确认**。抓到"新增行/新增 id"只说明服务端下发了它，名字与语义还要
> 研究线（物品名走 LoadoutEntry/dlbin，效果名走 effects CSV）才能补上；查不到就留空，**不猜**。

## 一句话用法

```bash
python -m hd2proxy content-watch --live     # 免游戏直拉四个端点 → 更新基线 → 出报告
python -m hd2proxy content-watch            # 只看已落盘的基线与最近一次 diff
python -m hd2proxy content-watch --scan     # 不用引擎：比盘上最近两代 items 目录快照
python -m hd2proxy content-watch --items 旧.json 新.json   # 指定两份目录快照
python -m hd2proxy content-watch --json     # 结构化输出（脚本/其它工具消费）
```

控制面同样可读（只读、不含账号与库存）：`GET http://127.0.0.1:17897/content-watch?token=…`

## 监控的四条线

| kind | 端点 | 存的是什么 | 怎么判"新" |
|---|---|---|---|
| `items` | `/api/Progression/items` | 服务端物品目录全量行 | 按 **mixId** 建键 diff（新增/消失/字段变化） |
| `status` | `/api/WarSeason/801/Status` | `planetActiveEffects`（哪颗星挂了哪个效果） | 效果 id 集合 + 逐星球增删 |
| `gwe` | `/api/WarSeason/GalacticWarEffects` | 效果定义表（317 条，比离线表权威） | 按 `id` diff 定义本身 |
| `config` | `/api/Configuration/GameClient` | 服务端特性开关（feature / onlineOverride…） | 按 section + `id32` diff |

**免登录实测（2026-12-08）**：上面前三个 + Status/GWE 全部是公共只读端点 ——
直拉 `/api/Progression/items` 得到 3109 行，与游戏内经过代理抓到的响应**规范化后完全相同**；
`Configuration/GameClient` 同样完全相同。只有 `/api/SeasonPass` 这类需要登录态。

⇒ 所以**不开游戏**也能侦察：服务端一上新，下次 `--live` 就能看到。客户端 build 换不换都不影响。

## 两个必须知道的判读坑

1. **`itemId` 不唯一，`mixId` 才唯一**。附件共享 optionId（实测同一 `itemId` 最多出现 39 行），
   按 `itemId` 建索引会把 3109 行折叠成 1863 行 —— 2026-12-08 的正控当场抓到过这个 bug。
2. **首次抓取只建基线**，不会把现有全部行报成"新增"。要判"新 build 新增了什么"，
   必须**先有旧基线**：换 build 前跑一次 `--live`（或让引擎跑过一次），换完再跑一次。

## 落盘

`%LOCALAPPDATA%\HD2ProxyStudio\runtime\content_watch\`（可用 `VMOD_DATA`/`HD2PROXY_STATE` 改根）：

```
items_baseline.json      items_snapshot（判据：mixId → 行）
status_baseline.json     星球 → effect id 列表
gwe_baseline.json        效果定义行
gameclient_baseline.json 服务端配置全文
last_*_diff.json         最近一次各类 diff（含 counts 与逐条明细）
diffs.jsonl              每次内容变化的追加流水
```

引擎（`engine/server.py`）在响应旁路里调用 `content_watch.observe_response()` ——
拿到的是**改写前的原始响应**，因此纯透传（passthrough）与改写模式下都能观测。

## 2026-12-08 首次记录（新 build 26926980，更新前 26568081）

抓包完整（39 个端点），但服务端目录**一个字节没变**：

- `items` 3109 行，逐行与更新前相同
- `Status` 88 颗星 / 61 个 effect id，+0 / -0
- `SeasonPass`（26 个战团）/ `ItemPackages` / `ProgressionPackages` / `levelspec` 与 **11-20** 抓包逐字节相同

唯一变化是服务端配置 `/api/Configuration/GameClient`：

```
featureConfiguration        22 → 23 条   新增 id32=3476400524  enabled  probability=100
onlineOverrideConfiguration 94 → 97 条   新增 3476400524（自身）
                                              2225983457  parent=3476400524  dataType=6 data="1008000"
                                              2005013140  parent=3476400524  dataType=7 data="true"
```

这三个 id 在离线目录与运行时 3109 行目录里都查不到 ⇒ 是**特性开关**，不是物品行；
语义要客户端侧映射才能解析。

**解读**：这次更新新增的武器/战备是**客户端侧**的东西（社区 datamine 来自客户端表/资源），
服务端目录还没下发。等新战团/新内容真正放行，`items` 会变，`content-watch` 会报出来 ——
上面那个新增开关 `3476400524` 是很可能的放行开关。

## 边界

- 只读：不发送自定义请求、不改写响应、不落账号/库存字段。
- 本仓不承载签名算法/密钥/UA 推导；效果与物品的**名字**属于研究线产物，不在本仓实现。
- 名字来源冻结在 2026-11-18：`data/catalogs/items.json`（3062 行）与 `effects.json`（312 条）。
  新行/新 id 显示"离线目录无"是**正常现象**，不是抓包失败。
