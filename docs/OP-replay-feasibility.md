# PUT 重放 / 密钥路线可行性评估（2026-12-05，只读）

> 约束遵守：**没有向服务端发任何请求**、未改改写链、未动 `customizePut`、未动 hosts/profile。
> 本文所有结论来自：仓库代码静态阅读 + 本机日志/capture 的历史与实时数据。

## 0. 三个问题的速答

| 问题 | 答案 | 依据 |
|---|---|---|
| 这份 PUT 有防重放吗？ | **不能判定**（但 body 里确定没有） | 4 份真实 PUT body 已核：只有 `mixId/modes/activeIndex/customizations`，**无时间戳、无 nonce、无计数器**。若有防重放只能藏在 header 或签名覆盖范围里 —— 而我们**没有 header 数据**。 |
| 签名密钥在游戏内存里吗？ | **未知**，三种形态需实测判别 | 硬编码常量 / 登录协商的会话密钥 / 服务端下发令牌。判别法见 §4。 |
| 可以自己发这个请求吗？ | **现在不能**（缺 header、缺密钥） | 唯一免密钥的路是**原样重放**；前提是 ①先能拿到完整 header ②服务端没有严格防重放。 |

## 1. ① 头信息可观测性：结论 = **必须改代码（= 必须换包）**

### 现状（静态确认）

- `hooks/capture.py::capture_request(path, body, hdrs, method, spec)` 确实**收到了 `hdrs`**，
  但函数体只写 body（和 path/method 参与哈希），**没有任何 header 落盘**；
  注释明写「绝不写 header/token」（`capture.py:91-92`）。
- `captures/index.txt` 的每条记录只有：时间 / `REQ PUT` / path / 字节数 / sha256。
- 日志侧：`server.py:410` 只有 `REQ <method> <path> <n>B` 一行（且仅 `--verbose` 时打）；
  **没有任何 header 名字**。
- 结论：**不改代码拿不到 header 名**。⇒ 需要加代码 ⇒ 需要重切包（重切包不需要窗口，生效要换包）。

### 顺带确认：转发链对 header 做了哪些事（这决定"原样重放"能不能成立）

`server.py:498-538` 的请求转发是**逐行复制客户端原始 header**，只做四件事：

1. 丢掉 `Connection:`（末尾统一补 `Connection: close`）；
2. 仅对 `paths.ALLOWED_PATH`（Status）剥掉条件头 `If-None-Match/If-Modified-Since/...`；
3. `stamp_identity_header()` 可能**追加** `X-HD2-Account` / `X-HD2-Account-Source`（我们盖的章）；
4. 请求侧改写生效时，`_fix_req_headers()` 只改 `Content-Length`。

⇒ **客户端的签名头（如果存在）是被原样转发到上游的**，也就是说：
- 它一定存在于我们手里的 `head` 字节里（只是没记下来）；
- 原样重放时**连 header 都不用重建**，整段 head 重发即可。

### 最小可观测补丁（草案，未落盘）

```python
# server.py，紧跟 capture.capture_request(...) 之后；只在 CUSTOMIZE PUT 上打一行
if "Customize" in path and method == "PUT":
    log("PUT headers: %s" % ", ".join(
        "%s:%d:%s" % (k, len(v), hashlib.sha256(v.encode()).hexdigest()[:8])
        for k, v in sorted(hdrs.items())))
```
- 打的是 **名字 / 值长度 / 值哈希前 8 位**，**不打原值** ⇒ 不泄 token；
- 一条日志就能回答：有没有 `X-...-Signature`、`Timestamp`、`Nonce`、`Authorization` 之类；
- 长度还能直接推算法（见 §4）。

## 2. 新增关键证据：22:19 那次 PUT **被服务端接受并持久化**了

这不是历史数据，是刚刚（22:19:15）发生的，时间线可复核：

```
22:19:15  gwe-req  PUT /api/Progression/Items/Customize/v2  187 B
          body = {"mixId":2112173638,"modes":[0,0,2,0],"activeIndex":0,
                  "customizations":[{"index":0,
                    "slots":[3207983096,3885038159,2163992125,3596468569,1393691251,0,0,0]}]}
22:19:16  gwe-dump /api/Progression/Items/Customize/v2  435 B（改写前、上游原始响应）
          其中 LAS-22 = {"mixId32":2112173638,"modes":[0,0,2,0],"activeIndex":0,
                         "customizations":[{"index":0,
                           "slots":[3207983096,3885038159,2163992125,3596468569,1393691251,0,0,0]}]}
```

对比：22:19 **之前**同一路径的 GET 里 LAS-22 是 `customizations: []`（12-02 起一直是空）。

slot 值解码：`3207983096 = 0xBF35EFF8`、`3885038159 = 0xE790FA4F`（这两条正是内存侧临时注册的附件），
`2163992125 / 3596468569 / 1393691251` 为既有值。

⇒ 三条硬结论：
1. **服务端不校验附件是否"真拥有"** —— 它接受并保存了 `0xBF35EFF8` / `0xE790FA4F`；
   > 已归档到仓库（防 `%LOCALAPPDATA%` 被清）：`evidence/las22-2026-12-05/customize_put_request_187B.json` 与
   > `evidence/las22-2026-12-05/customize_get_response_after_put_435B.json`（含 sha256 与采集索引）。
2. **持久化生效** —— 紧接的 GET 就能读到新预设（不是只在本地显示）；
3. 这条 PUT 是**客户端自己发的**（签名天然有效）⇒ 它**不能**证明"我们能自己发"（那是 L1/L3 的事）。

## 3. ② 原样重放能力设计（待授权，未实现）

要点（都不落盘 token）：

- **内存保留**：在 `Proxy` 上加 `self._last_put = {"ts", "method", "path", "head_lines", "body"}`，
  `head_lines` = 客户端原始请求行 + 全部 header 行（**含签名头，不写盘**）；
- **控制面端点**：`POST /replay-customize`（沿用 `control.py` 的 token 鉴权 + 仅回环），
  可选参数 `{"body": "<file>}"`（L3 用）与 `{"dry_run": true}`；
- **CLI**：`hd2proxy replay-customize [--body <path>] [--dry-run] [--wait-seconds N]`；
- **默认永不自动发**：只有显式调用才发一次；每次调用记 audit 日志（时间/是否改 body/响应码/响应体前 200 B）；
- 发送实现可复用现有上游连接逻辑（引擎本来就每条请求新建上游 TLS + `Connection: close`）。

风险点：重放会真的写服务端存档 ⇒ 必须带 `--dry-run` 默认关、并在每次调用前打印将要发送的 body 摘要。

## 4. ④ 密钥路线可行性判据清单（全部"只读可观测"，不需要先逆二进制）

拿到 header 之后，按下面这张表就能定性：

| 观测量 | 怎么取 | 判读 |
|---|---|---|
| 签名头名称 | §1 的日志行 | 有 `X-...-Signature`/`HMAC`/`Authorization` ⇒ 签名在 header |
| 签名值**长度** | 同上 | 32 hex→MD5/HMAC-MD5；40 hex→SHA1；**64 hex→SHA256/HMAC-SHA256**；44 base64→HMAC-SHA256；128 hex→SHA512 |
| 是否随**时间**变化 | 隔几秒让客户端重复同一操作，比两次签名 | 变了 ⇒ 含时间戳/nonce；不变 ⇒ 纯 body 绑定 |
| 是否随**body**变化 | 同路径同 body 两次（客户端重发） | 变 ⇒ 签名覆盖 body |
| 是否随**会话**变化 | 跨两次登录（token 不同）比同一 body 的签名 | 变 ⇒ 会话/令牌派生（内存里能找）；不变 ⇒ 硬编码常量 |
| 是否有独立**时间戳头** | header 名列表 | 有 `X-Date`/`Timestamp`/`Nonce` ⇒ 防重放存在，L1 需原样带 |

**关键**：我们已经是 MITM，明文请求全在手上 —— 上面每一条都是"下次客户端发 PUT 时记一行日志"就能拿到的，
**不需要碰游戏内存、不需要逆二进制**。

## 5. 判定阶梯（L1–L4）与生死线

| 级别 | 动作 | 通过的含义 | 不过我方的结论 |
|---|---|---|---|
| L1 | 原样重放（body+header 都不改） | 无严格防重放 ⇒ 重放可行 | 有防重放（时间窗/nonce），需重新设计 |
| L2 | 隔 5 分钟再放一次 | 无时间窗 | 时间窗存在 ⇒ 只能"即时重放" |
| **L3** | 改 body 的 slots、**沿用原 header** | 签名**不覆盖 body** ⇒ 我们可自由设置配装 | `10002026` ⇒ 签名覆盖 body ⇒ **必须走密钥路线** |
| L4 | 若 L3 也过 | 服务端根本不校验签名（那我们之前 10002026 另有原因） | — |

**L3 是生死线**，与你判断一致。预判：12-02 我们**只改 body 不改 header** 就被拒 4/4 次（`10002026`），
这本身就是"签名覆盖 body"的**强证据** —— 所以 L3 大概率不过。
⇒ 现实的目标应调整为：**L1/L2（原样重放）有用吗？** 有用，但只在"客户端自己发过我们想要的那次请求"时有用。

## 6. 对"战略性判断"的评估

你的判断：**即使能自己发 PUT，body 里只有 `slots`，改不了注册表与 progression 组；所以价值不是"打开页面"，
而是"跳过页面、直接设置任意配装并持久化"。**

评估：**方向成立，且 22:19 的证据已经证实了关键一环**（服务端接受任意 att id 并持久化）。但要分三层说清：

1. **"绕过页面写配装并持久化"** —— ✅ **已被 22:19 实证**（虽然那次是客户端替我们发的）；
   ⇒ 只要我们能拿到一次有效签名（或让客户端发一次），配装就能落库。
2. **"我们能自己发"** —— ⚠ **取决于 L3**。若签名覆盖 body，就只能原样重放 ⇒ 只能重放客户端**已经发过**的配装，
   无法任意指定 ⇒ 这条路的价值大幅缩水。
3. **"游戏内生效"** —— ⚠ **未验证**。服务端存了不代表客户端渲染/应用到战斗。
   我们有一条反向线索：11-29 的响应里 LAS-22 本来就有真实 5 槽 preset（`...1393691251`），
   而 12-02 面板读数仍是 004（FIRE LIMIT=4）；不过那次 `modes` 不同（`[0,2,2,0]` vs `[0,0,2,0]`），
   不能定论。现在 22:19 的持久化正好提供了**一个干净的端到端验证机会**：重启游戏（不做内存写）看面板读数是否跟着变。

**与内存路线对比**：若 1 成立且 3 也成立，这条路确实更干净（不碰内存、无崩溃风险、不用每局重放）；
但 3 的验证成本很低（一次重启后的面板读数），建议**先验 3 再决定是否投入 L1/L2**。

## 7. 需要授权的下一步（我不动手，等你点名）

| # | 动作 | 需要什么 |
|---|---|---|
| A | 落 §1 的 header 观测补丁（+ §3 的重放能力） | 重切 staging（不需窗口） |
| B | 换包 + 重启 | **窗口**（你给） |
| C | 跑 L1/L2（原样重放、5 分钟后重放） | 窗口 + **你的明确授权**（会真的写服务端） |
| D | 跑 L3（改 slots 沿用原 header） | 同上；**这一步会定"能不能自己发"的生死** |
| E | 验证"持久化是否游戏内生效" | 用户重启游戏一次、看 LAS-22 面板读数（无需换包） |

> E 是最便宜且现在就能做的一条：22:19 的那份预设已经在服务端了，重启后如果面板读数变化，
> 说明"持久化 ⇒ 生效"成立；如果不变，说明客户端对未拥有附件的预设仍走默认值 —— 那我们这条路的价值也要重估。

## 8. 落地情况（A 已实现，随本次提交进 `0.12.1-alpha.1`）

- **头指纹**：`server.py::_header_fingerprint()`，Customize PUT 每个请求一行 `名字:长度:sha8`；
  格式样例：`content-type:16:ab12cd34, x-...-signature:64:deadbeef`（**值不外泄**）。
- **内存重放**：`Proxy._remember_customize_put()` / `replay_customize_put()`；
  保存 `(method, path, head 字节, body)` 于 `self.last_customize_put`，**无任何写盘路径**；
  `REPLAY_MAX_BODY = 256 KB` 上限，防异常请求把内存撑大。
- **控制面**：`GET /replay-customize` 只回 `{available, ts, method, path, body_bytes, body_sha8, header_names}`；
  `POST /replay-customize` 必须 `confirm: true` 才真发，否则 dry-run。
- **CLI**：`hd2proxy replay-customize`（默认 dry-run；`--send` 才发；`--body-file` = L3）。
- **token 不落地的保证**：①不写任何文件 ②日志只打长度/哈希 ③控制面响应只回头**名字**列表
  ④异常只打 `repr(e)` 不带 payload ⑤`capture` 策略未变（仍只写 body）。

## 9. E 结果的决策规则（已定，不等结果）

| E 结果 | 含义 | 后续 |
|---|---|---|
| `FIRE LIMIT` 002 / `MAGAZINES` 009 | **持久化生效** | 投 B/C/D：换包 → L1 原样重放 → L2 隔 5 分钟 → L3 改 slots（生死判据） |
| `FIRE LIMIT` 004 / `MAGAZINES` 006 | 对**内存临时注册的附件**，服务端预设不生效 | **不再投 B/C/D**；本线收在「机制已查清、但服务端预设对临时附件无效」 |

> 口径统一（避免误读）：**原样重放可行（若 L1/L2 通过）、任意构造大概率不可行（L3 预判不过）**。
> 不要把这条路理解成"能随便改配装"——12-02 只改 body 被拒 4/4 已是"签名覆盖 body"的强证据。
