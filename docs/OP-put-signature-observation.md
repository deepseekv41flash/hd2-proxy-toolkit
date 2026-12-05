# Customize PUT 请求头观测（2026-12-05 22:33:52，只读）

> 新包 `0.12.1-alpha.1` 的 `_header_fingerprint()` 产出：**只有 名字:值长度:值sha8，没有原值**。
> 这一步**没有向服务端发任何请求**（只观测客户端自己发出的 PUT）。

## 原始日志行

```
22:33:52 CUSTOMIZE PUT headers: accept:16:bacb769b, accept-encoding:4:c8d77bf4, 
accept-language:5:5c49f88d, authorization:44:c39a8353, content-length:3:d48ff4b2, 
content-type:16:bacb769b, ct:16:bc9e2378, host:35:81dd3f94, key_id:4:8eece29e, 
user-agent:72:c297d8ec, x-signature:44:48ccdc7c
```

## 判读（按长度推算法，无需逆二进制）

| 头 | 长度 | 判读 |
|---|---|---|
| `x-signature` | **44** | base64(32 B) ⇒ **几乎确定 HMAC-SHA256** |
| `key_id` | **4** | **密钥标识（不是密钥）** ⇒ 带 key id 的多密钥/会话密钥方案 |
| `ct` | **16** | **时间戳/nonce 头号候选**（client-time / content-tag）；也符合 base64(12 B) |
| `authorization` | 44 | 会话凭据；与 x-signature 同长，可能同族 |
| `accept` / `content-type` | 16 / 16 | 都是 `application/json`（哈希相同 ⇒ 值相同） |
| `accept-encoding` / `accept-language` / `host` / `user-agent` | 4 / 5 / 35 / 72 | gzip / en-US / 域名 / UA |
| `content-length` | 3 | `213` |

## 这一次 PUT 本身（客户端自发，已被服务端接受）

- body 213 B：`mixId = 2852344585`（不是 LAS-22），`customizations[0].slots` 8 个槽全有值；
- 22:33:53 的 GET 里该武器返回**完全相同**的 slots ⇒ **PUT 返回成功并持久化**；
- 原始 body 备份：`%LOCALAPPDATA%\HD2ProxyStudio\captures\req_PUT_eed90a78_api_Progression_Items_Customize_v2.json`。

## 还缺什么：需要**第二个 PUT 样本**

拿两次指纹逐头对比哈希，就能判定每个头是否每次变化：

| 观察结果 | 结论 |
|---|---|
| 只有 `x-signature` + `ct` 变 | `ct` 是每请求变化量（时间戳/nonce 候选） |
| 只有 `x-signature` 变 | `ct` 是静态标签；防重放只能靠签名覆盖它 |
| `key_id` 跨**会话**变化 | 会话密钥；跨会话重放会失败 |
| `authorization` 跨会话变化 | 会话 token；同样限制重放窗口 |

## L1（原样重放）执行前清单

1. 原始 body 已备份（见上）；**重放会覆盖该武器当前配装**（本次为同值覆盖）；
2. 只发一次；发完立刻停、回报；
3. 200/空响应 ⇒ 无严格防重放；**非 200 或 `10002026` ⇒ 立即停**，不试 L3；
4. ⚠ 重放依赖**当前引擎进程内存**里的 `last_customize_put`；引擎重启后需客户端重发一次 PUT 重新捕获。

## L1 结果（2026-12-05 22:35:03，只发一次）

```
sent_at   : 2026-12-05T22:35:03
engine log: 22:35:05 CUSTOMIZE REPLAY 已发送（body 213B，body_changed=False，status=422）
```

- 请求与 22:33:52 那条**逐字节相同**（含 `x-signature` / `key_id` / `ct` / `authorization`）；
- 间隔 71 秒后重放 → **422**（非 200）⇒ **原样重放不可用**（`ct`/签名有时效或一次性约束）；
- 按纪律**未重发、未进 L3**；
- ⚠ 取证缺陷：响应体丢失（取证脚本 GBK 解码崩）。已补 `tools/replay_l1.py`（utf-8 + 落盘），后续不再丢。

## 待验证的下一个关键点

- **秒级重放**：客户端发完 1~2 秒内立刻原样重放，判断时效是"60 秒级窗口"还是"一次性/纳秒级"。
  这是能否救活原样重放的唯一变量；**需要单独授权**（会再往服务端发请求）。
- **第二指纹样本**：判定 `ct` 是否每请求变化、`key_id` 是否跨会话变化。

## 第二指纹样本（22:36:52）与逐头对比

| 头 | 22:33:52 | 22:36:52 | 判定 |
|---|---|---|---|
| `ct` | 16 / `bc9e2378` | 16 / `e23c2cc2` | **变了** ⇒ 每请求变化（时间戳/nonce 坐实） |
| `x-signature` | 44 / `48ccdc7c` | 44 / `de4a67f1` | **变了** ⇒ 覆盖了变化的输入（body 或 ct） |
| `content-length` | 3 / `d48ff4b2` | 3 / `01d54579` | 变了（body 213 B vs 178 B） |
| `key_id` | 4 / `8eece29e` | 4 / `8eece29e` | **不变**（同一会话内） |
| `authorization` | 44 / `c39a8353` | 44 / `c39a8353` | **不变**（同一会话 token） |
| 其余 6 个头 | — | — | 全部不变 |

推论：`ct` 是每请求变化的量，且被 `x-signature` 覆盖（或服务端单独校验其时效）——
与 L1"逐字节相同、71 秒后 422"完全一致。`key_id` 是否随**会话**变化，需要跨会话样本；
但 L1 已否掉原样重放，这一点不再影响结论。

第二次 PUT（`mixId=3428996225`）同样被服务端接受并持久化（紧随的 GET 复核一致）。
