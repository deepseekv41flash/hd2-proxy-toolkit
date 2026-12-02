# v0.12.0-alpha.1 — 新能力：**把任意武器的配件槽写进服务端存档**（请求侧改写 PUT）

> ## ★ 结论更新（2026-12-02 实机，见 v0.12.0-alpha.2）
> **请求侧改写（本文件描述的能力）实测不可用**：改 body 后被服务端以
> `errorCode 10002026`“The message signature is missing or invalid”拒绝（4/4 次）。
> ⇒ **后端对请求体做消息签名校验**，MITM 层无法在不持有签名密钥的情况下改动写入内容。
> 「build 独立、抗版本更新」这个卖点**只对"不依赖 RVA"成立，不覆盖"能自由改 body"**；签名一挡，能力归零。
> 该代码保留（默认关）仅作记录。**响应侧注入（改显示、不持久）仍然可用**，见 `docs/OP-customize-put-acceptance.md`。


> 2026-12-02 · 预发布（alpha）· 新能力（`0.11.0-alpha.3` → `0.12.0-alpha.1`）

## 一句话

在 HTTP 层拦截客户端发往 `PUT /api/Progression/Items/Customize/v2` 的写请求，
把配置指定的「武器 mixId / 槽下标 / 附件 optionId」写进去再转发 —— 于是**服务端**存下这个值，
**重启也不丢**。不改内存、不改 `dl_bin`、不需要游戏 build 偏移。

## 为什么这条路成立（实测依据）

* 配件状态是「**客户端自写 → 服务端持久化**」：客户端按武器逐条 PUT
  `{mixId, modes[4], activeIndex, customizations:[{index, slots[8]}]}`，服务端存下，
  下次登录 GET 时返回。⇒ 改 GET 响应只能骗一次读（旧的"响应侧改写"实测**不生效**），
  要**持久**只能改客户端发出去的那条 PUT。
* **服务端语义 = merge**（2026-12-02 隔离实测）：某武器连发 6 条 modes-only PUT
  （body 里没有 `customizations`），其后 2 秒内的 5 次 GET 里该武器的 slots 仍是完整的上一版值。
  反证：若为 replace，玩家每次切射击模式都会清空自己的预设 —— 那会是全局 bug。
* **现有请求通路 wire 级正确**：我们的引擎转发过的 6 条 modes-only PUT 之后，
  服务端 GET 里该武器的 `modes` 变成了最后一条 PUT 的值 `[3,0,2,0]`
  ⇒ 服务端确实接受我们转发的 body（Content-Length / 无分块都对）。
* **preset 级语义未观测**（真实记录都只有 1 个 preset），所以实现坚持
  「**读-改-写全量**」：整条记录（modes + activeIndex + 8 槽）一起回写。

## 为什么它比内存补丁更耐用

**build 独立性**：只认这条 HTTP 路径与它的 JSON 形状，不认 RVA / 签名 / 模块偏移 / build 号。
游戏更新换二进制不影响它 —— 这是本能力的核心卖点，不是附带好处。

## 怎么用（默认关，必须显式打开）

profile 里加一段（`experimental.customizePut`）：

```json
{
  "experimental": {
    "customizePut": {
      "enabled": true,
      "edits": [
        {"mixId": 2112173638, "slots": {"4": 1450370231}}
      ]
    }
  }
}
```

* `mixId`：武器 mixId（任意武器，无白名单、无特例）；
* `slots`：`{槽下标: optionId}`，下标 0–7（实测 0=下挂、1=光学、4=弹匣/散热）；
* `allIndexes`：`true` = 同时改该武器的全部预设；默认只改 `activeIndex` 那一组；
* `createIfMissing`：默认 `true`（服务端本来没有预设时新建一组，槽值只填你指定的那一个）。

**边界（必须知道）**：写入是**触发式**的 —— 只有客户端真的发出该武器的 PUT 才有东西可改。
面板显示 `CANNOT EDIT` 的武器照样可以 —— 实测有效的触发是**调该武器的瞄具倍率**（`modes` 字段变化；
2026-12-02 测试号 LAS-22 就是这样连发 4 条 modes-only PUT），其次才是"在军械库里选中/查看"或
"带它进一次任务"。但若某武器连一次 PUT 都不产生，本能力对它无效。
打开开关 ≠ 自动生效。

**生效窗口**：写入在「玩家再次操作该武器配件」之前有效。玩家一进该武器的改装界面并做出选择，
客户端会用自己的 `customizations` 把我们的值覆盖掉。跨会话是保留的（下次 GET 读回我们的值）。

## 三道闸（写的是别人的存档）

1. **缓存完整性**：写入用的 baseline 只能来自引擎亲眼见过的记录 —— 每次 `GET Customize/v2`
   响应、以及每条**带 customizations 的 PUT body** 都会刷新缓存；
2. **无缓存不改写**：拿不到这把武器的记录就放行原始请求（fail-open）+ 日志
   `CUSTOMIZE PUT skip: no-cache`，宁可这次不生效，也不用缺失的数据去构造全量 body；
3. **写出前不变量断言**：构造出的 body 里除目标槽外每一槽都必须等于 baseline，
   不等就放弃改写、放行原 body、日志 `skip: assert`。

另外：任何解析/改写/长度异常一律 fail-open；带 `Transfer-Encoding`（分块）的请求不改写。

## 写前备份与还原

每次改写在 `runtime/customize_put_backup.jsonl` 追加一行：
时间 / mixId / 槽 / 旧值→新值 / 当时用的缓存快照 / **写之前的完整记录**。

```bat
hd2proxy.exe customize-put show                 :: 看最近 10 条改写与写前预设
hd2proxy.exe customize-put show --mix-id 2112173638
hd2proxy.exe customize-put restore --mix-id 2112173638
hd2proxy.exe customize-put restore --mix-id 2112173638 --profile <profile.json>
```

`restore` 取**最早那次写之前**的状态，生成一条还原配置（原本没有预设就生成
`{"clearPresets": true}`，把预设清空）；加 `--profile` 会直接写进 profile，重启引擎后生效。

## 验收

**第一步（零风险，先跑）**：干净账号 + **开关不打开** → 行为与现状完全一致（默认关 ⇒ 对任何人零影响）。

**第二步（测试号，双向往返）**：

```
起点 customizations 空          → 面板 FIRE LIMIT 004（走 dl_bin 默认 Standard）
① slot4 = 0x53120A73 (Rapid)    → 重启 → 应为 002
② slot4 = 0x5672E4B7 (Standard) → 重启 → 应为 004
③ 清空预设（clearPresets）      → 重启 → 应为 004
```

每次写完**不要**去动该武器的配件界面（否则会被客户端覆盖）。（操作级步骤见
`docs/OP-customize-put-acceptance.md`；触发写入的首选动作是**军械库里选中该武器**。）

## 测试

单测 +18（三道闸 / 全量重写 / 幂等 / 非目标武器 / 坏 body fail-open / clearPresets /
配置校验 / CLI 解析）+ 2 条引擎端到端（改写开启时上游收到的是**全量记录且 Content-Length 已修正**；
开关关闭时**逐字节原样转发**）。全量 **820 passed、GATE=PASS**。

## 边界声明

* 只碰**服务端记录**（经 HTTP PUT），**不碰运行期内存**；
* 服务端是否校验 optionId 归属/合法性**仍未观测** —— 它影响"能写什么"，不影响"能不能写"；
  若写入后面板数字没变，第一嫌疑就是它。
