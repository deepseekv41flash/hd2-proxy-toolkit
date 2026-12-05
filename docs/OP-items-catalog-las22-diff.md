# 运行时 items 目录落盘 + LAS-22 逐字段 diff（2026-12-05）

> 只读调研：不动 hosts / profile / `customizePut`；不发请求、不改运行中的引擎。

## TL;DR

1. **运行时目录已可得**：`/api/Progression/items` 一直在被 `capture` 落盘，只是按内容 sha256
   命名并「已存在就跳过」，所以同一个 build 里再抓不会产生新文件 —— 看起来像"没落盘"。
   本次另加**专职落盘**（原始字节 + 解析 JSON 各一份，见 §4），下次引擎运行起生效。
2. **items 行不是「可改装开关」所在层**：LAS-22 与可改装对照的 9 个共同字段里只有
   `tags` / `buyPrice` 不同，而这两种取值在同一 category 的**可改装**武器里分别有 25 把和 7 把
   ⇒ 都没有判别力。
3. `cat`（`progressionCategory`）两把相同 = `1`；`parentId` 两行都**没有这个键**，
   同 category 119 行里也没有一行 `parentId` 非空 ⇒ "LAS-22 的 parentId 是 None"成立，但不是判别位。
4. 两个额外事实（都指向"不是这些常规原因"）：
   * LAS-22 **有** customize 记录（5 槽完整），不是"没有记录"；
   * 原始 inventory 里没有 LAS-22，但**一键解锁会把它按 `amount=1` 补进去**
     （离线 replay 复现）⇒ 客户端视角它是"已拥有"。

## 1. 数据来源（可复核）

| 用途 | 文件 | 说明 |
|---|---|---|
| 运行时 items 目录（3108 行） | `%LOCALAPPDATA%\HD2ProxyStudio\captures\376a6a77_api_Progression_items.json` | 575,933 B；`index.txt` 记录 `20261129T115831Z /api/Progression/items 575933 376a6a77b65b763c0c44332555ce45ae3abe945a371e699bab2cdf736a00ecb9 json` |
| 有改装记录的武器（74 把） | `%LOCALAPPDATA%\HD2ProxyStudio\captures\7b9e3608_api_Progression_Items_Customize_v2.json` | 15,853 B |
| 原始 inventory | `%LOCALAPPDATA%\HD2ProxyStudio\captures\5b1cc134_api_Progression_inventory.json` | items 970 行 / customization 149 条 |
| 离线目录（**已过期，勿用**） | `data/sources/progression_item_catalog.json` | 旧 build：3020 行，**不含 LAS-22** |

为什么今天是这份：`21:06:39 UNLOCK 运行期目录已缓存 3108 行` 那条响应**没有**产生新 capture 文件 ——
`hooks/capture.py` 按 `sha256(raw)` 命名、同名直接 return，因此内容与已有 3108 行那份一致。
另核：两份 3108 行 capture（`376a6a77` / `71c0399c`）对下面两行**逐字段完全相同**，取哪份都不影响结论。

> ⚠ **来源强度（2026-12-05 补充核实）**：今天 capture 只落了 3 条 `/api/Progression`，items/customize/inventory 都**没有**新文件（冻结包 `0.11.0-alpha.3` 的 capture 行为与新版不同）。所以"今天这份 = Nov 29 那份"目前只有**行数 3108 一致**这一项证据，不是逐字节确认。两条目标行在 Nov 25 / Nov 29 两份 capture 之间逐字段相同（稳健度：中高）；要逐字节确认，需等新包把运行时目录直接落盘（§4）。

复跑：

```
python tools/items_row_diff.py \
  --items "<captures>\376a6a77_api_Progression_items.json" \
  --mixid 2112173638 --mixid 4101644410 \
  --customize "<captures>\7b9e3608_api_Progression_Items_Customize_v2.json"
```

## 2. 两行并排（全部字段）

| field | LAS-22 `2112173638` | 对照（可改装，能量）`4101644410` | 相同 |
|---|---|---|---|
| itemId | 2112173638 | 4101644410 | ✗ |
| mixId | 2112173638 | 4101644410 | ✗ |
| isConsumable | false | false | ✓ |
| requiredLevel | 0 | 0 | ✓ |
| progressionCategory | 1 | 1 | ✓ |
| tags | `[3047824061]` | `[]` | ✗ |
| requiredItems | `[]` | `[]` | ✓ |
| buyPrice | `[]` | `[{"mixId":3481751602,"amount":400,"flags":0}]` | ✗ |
| sellPrice | `[]` | `[]` | ✓ |
| parentId | **键不存在** | **键不存在** | ✓（同为 null 语义） |
| maxCap | 键不存在 | 键不存在 | ✓ |

**共同键 9 个，取值不同的只有：`itemId`、`mixId`、`tags`、`buyPrice`。**
前两个是身份，不可能是开关；后两个的判别力见下节。

## 3. `progressionCategory = 1` 内的取值分布（119 行）

| field | 分布 |
|---|---|
| isConsumable | 恒 `false`（119/119） |
| requiredLevel | `0`×110、`1`×9 |
| progressionCategory | 恒 `1` |
| requiredItems | 恒 `[]`（119/119） |
| sellPrice | 恒 `[]`（119/119） |
| parentId | 键存在 **0/119**（无一行非空） |
| maxCap | 键存在 **0/119** |
| tags | `[]`×75、`[1170842126]`×8、`[3054952664]`×6、`[1100123972]`×5、`[2708884444]`×5、`[3047824061]`×5 … |
| buyPrice | `[]`×103；其余为 `{mixId:3481751602, amount:...}`（200 / 615 / 400 / 300 …） |

### 行形状 × 有无改装记录（同一 category）

"形状" = (isConsumable, requiredLevel, progressionCategory, tags非空, requiredItems非空,
buyPrice非空, sellPrice非空, parentId非空)：

| 形状 | 有改装记录 | 无改装记录 |
|---|---|---|
| `(F,0,1,F,F,F,F,F)` | 23 | 40 |
| **`(F,0,1,T,F,F,F,F)` ← LAS-22** | **25** | 10 |
| **`(F,0,1,F,F,T,F,F)` ← 对照** | **7** | 5 |
| `(F,1,1,T,F,F,F,F)` | 3 | 2 |
| `(F,1,1,T,F,T,F,F)` | 0 | 4 |

**LAS-22 这个形状在"有改装记录"的武器里有 25 把**（其中含 `3866352840`）——
所以 `tags` / `buyPrice` 这两处差异不可能是"能不能改装"的开关。

## 4. 本次新增：运行时目录专职落盘

- `engine/paths.py`：`ITEMS_CATALOG_DIR = RUNTIME / "items_catalog"`；
- `engine/server.py`：在 `ITEMS_PATH` 分支（`_unlock_all_enabled()` 缓存之前）加
  `_dump_items_catalog(rbody, plain)` —— **只读旁路**：不参与改写、不影响转发；
  按 sha256 去重（同内容不重复落），异常只记日志不打断请求；
- 落盘两份：`items_<ts>_<sha8>.raw`（上游原始字节，gzip 就存 gzip）+
  `items_<ts>_<sha8>.json`（解析后 `ensure_ascii=False, indent=1`）；
- 日志：`ITEMS 运行时目录已落盘 → <path>（3108 行，sha=xxxxxxxx）`。

**注意**：当前跑着的引擎是 `D:\mod\release-test\current` 里的**冻结包 `0.11.0-alpha.3`**（11-27 构建），
所以这次改动要等**重新构建 + 启动**后才会真正落盘；本轮结论用的是 capture 里那份同内容数据。

## 5. 两个额外事实（都不是"常规原因"）

1. **LAS-22 有 customize 记录**（`7b9e3608` 里）：
   `modes=[0,2,2,0]`、`activeIndex=0`、1 组 preset，
   `slots=[3651359518, 841650739, 2163992125, 3596468569, 1393691251, 0,0,0]`（五槽完整）。
   ⇒「LAS-22 没有改装记录」这个旧判断是错的（"记录存在但 `customizations: []`"才是 12-02 见到的形态）。
2. **LAS-22 是 29 条子行（附件）的父节点**：`parentId == 2112173638` 的行**正好 29 条**
   （对照 4101644410 是 23 条）—— 与"写入前就已有 29 条实例"完全对上；
   `unlock_all.customizable_weapons()`（判据 = 出现在 `parentId` 里）也**包含** LAS-22
   ⇒ 按引擎自己的口径它属于"可改装武器"。
3. **inventory 侧**：原始响应（970 行）里**没有** 2112173638，但 `customization` 数组里有它的记录；
   用当前 profile（`inventory.unlock_all=true`）+ 运行时目录离线 replay：新增 2141 行，
   客户端会收到 `{"mixId":2112173638,"amount":1,"isDiscovered":false}` ⇒ 客户端视角是"已拥有"。

## 6. 结论

- 在 `/api/Progression/items` 的每武器行上，**找不到能把 LAS-22 和可改装武器区分开的字段**：
  9 个共同字段中仅 `tags` / `buyPrice` 有差异，而这两种取值在可改装武器里大量共存。
- `cat` 相同（都是 `1`）；`parentId` 都是空（且同 category 无一行非空）。
- "没记录 / 没实例 / 没拥有"三条常规解释**都不成立**。
- ⇒ 建议下一步换层：**存档 / 账号解锁层**（`/api/Progression` 合并后存档里的 arsenal/unlock 状态、
  战团领取名单），或客户端"武器是否出现在可选 loadout 列表"的判定；再配合一次单变量注入实验定位。
