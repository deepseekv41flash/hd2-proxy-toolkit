# 21:06 `/Items/Customize/v2` 响应体取证（2026-12-05）

> 只读。不改写链、不开关 `customizePut`、不动 hosts/profile。

## 三问三答（结论先行）

1. **LAS-22（`2112173638` / `0x7DE53646`）有没有条目？**
   **有**。而且它在"注入前"的 4 条服务端原始记录里 —— 不是引擎补的。

2. **`customizations[].slots[]` 是全零还是真实值？`index` / `activeIndex` 是什么？**
   **`customizations` 是空数组 `[]`** —— 不是"全零 slots"，是**根本没有 preset**，
   所以没有 `slots` / `index` 可读。该条目本身：`activeIndex: 0`、`modes: [0,0,2,0]`。
   完整原文：
   ```json
   {"mixId32": 2112173638, "modes": [0, 0, 2, 0], "activeIndex": 0, "customizations": []}
   ```

3. **是不是我们 `inject_customizations()` 补的？**
   **不是**。该函数只给"响应里完全没有条目的可改装武器"追加一条
   `{modes: [], activeIndex: 0, customizations: [{index: 0, slots: [0]*8}]}`；
   LAS-22 本来就有条目 ⇒ 被跳过 ⇒ **注入前/后逐字节相同**（见下方工具输出）。

## 关于"21:06 那份原文"为什么拿不到

今天这份 body **没有落盘**，两个原因叠加：

- 正在跑的引擎是 `D:\mod\release-test\current` 里的**冻结包 `0.11.0-alpha.3`（11-27 构建）**，
  而 `_dump_customize_body` 是 **12-02** 才加的（commit `4904821`）⇒ 今天不可能写 dump；
  所以 `runtime/customize_dump/` 里只有 12-02 的 5 个文件。
- `capture` 今天只落了 3 条 `/api/Progression`（`captures/index.txt` 的 `20261205` 行），
  customize / items / inventory **都没有新文件** —— 这个冻结包的 capture 行为与新版不同（原因未定位）。

## 替代物：能确证的"实发 body"

`C:\Users\Admin\AppData\Local\HD2ProxyStudio\runtime\customize_dump\customize_20261202T162141_+55.json`

- 6,224 B，sha256 `4ad99b6b3d89c3dea36737a6125c25d04e888516dd2283958160d91046fd0dcb`
- 与 `customize_20261202T161046_+55.json`、`customize_20261202T133716_+55.json` **逐字节相同**
  （三次都是 `+55`、两次注入均关的运行 ⇒ 同一份 body）
- 今天 21:06:45 同样是 `CUSTOMIZE REWRITE +55`、配置同型 ⇒ 结构同型；
  但**未能逐字节确认**（今天的原始响应没落盘）。这是本次取证唯一的残余不确定。

拆解（工具输出）：

```
# entries: 59 = 注入前 4 + inject_customizations 补的 55
## mixId32 2112173638
  注入后（实际发给客户端）: {"mixId32": 2112173638, "modes": [0,0,2,0], "activeIndex": 0, "customizations": []}
  注入前（服务端原始记录）: {"mixId32": 2112173638, "modes": [0,0,2,0], "activeIndex": 0, "customizations": []}
  是否由 inject_customizations 补的: False
  前后是否一致: True
```

复跑：`python tools/customize_body_inspect.py --body <dump> --mixid 2112173638 --mixid 4101644410`

## 注入前的 4 条服务端真实记录（全部）

```json
{"mixId32": 458198946,  "modes": [0,0,0,2], "activeIndex": 0, "customizations": [{"index": 0, "slots": [0,0,0,0,0,0,0,0]}]}
{"mixId32": 925809350,  "modes": [1,0,0,0], "activeIndex": 0, "customizations": []}
{"mixId32": 358989959,  "modes": [0,0,0,1], "activeIndex": 0, "customizations": []}
{"mixId32": 2112173638, "modes": [0,0,2,0], "activeIndex": 0, "customizations": []}
```

**注意**：对照武器 `4101644410` **不在**这 4 条里 —— 它在响应里是**引擎注入的零槽条目**
（`modes: []` + `slots:[0×8]`）。也就是说"有没有服务端改装记录"**不能**解释两者的面板差异：
一个有那么但空预设，另一个没有却被注入成零条目，二者在 HTTP 层是同一种"无有效预设"状态。

## 对 `docs/LAS22-EXTENDED-FIRELIMIT-CONCLUSION.md` §5.2 的更正

原文：
> LAS-22 未上架、`CANNOT EDIT`，客户端对**没有改装条目**的武器直接忽略账号侧 customize 记录，一律用武器定义默认值。

- ✔ "未上架 / `CANNOT EDIT`" 是实机现象，保留；
- ✘ "**没有改装条目**" **不成立**：条目存在，缺的是**预设**（`customizations: []`）；
- ⚠ 12-02 13:40:50 我们确实发出过一条**合法预设**（`slot4 = 1450370231`，
  已核它在 LAS-22 的 29 条子项 `itemId` 里 ⇒ 是合法选项），dump 也证明送达；
  若当时面板确为 004，则"给 LAS-22 造 preset"这条路在 HTTP 层**已经走过一次且没生效**。

## 两条候选开关（按证据强弱）

1. **真实拥有关系（最强候选）**：注入前 `inventory.items`（970 行）里**没有** LAS-22，
   而对照 `4101644410` 有（`{"mixId":4101644410,"amount":1,"isDiscovered":false}`）。
   unlock-all 只是把 LAS-22 **补一条库存行**（离线 replay 已验证），
   但军械库"可编辑"可能认的是另一份拥有关系（存档 / 账号层）⇒ 值得一次单变量实验。
2. 客户端武器表 / manager 侧（HTTP 层无解）。

## 建议下一步（最小实验，两个变量分开）

- 变量 A（缺预设）：给 LAS-22 造**非零合法预设**（如 `slot4=1450370231`），看面板；
- 变量 B（缺拥有）：让 LAS-22 进入**真实拥有**路径（存档/账号层），看面板；
- 两者分开做，才能判定到底是"缺预设"还是"缺拥有"。
- 另：要让下次能直接拿到"实发 body"，需要把 12-02 的 dump 代码带上（**重建 `release-test/current`**）。
