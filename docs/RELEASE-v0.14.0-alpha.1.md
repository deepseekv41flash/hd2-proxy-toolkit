# v0.14.0-alpha.1 — 新：一键解锁并入未上架战备 / 上游可走 SOCKS5 / 上游连接复用

> **状态：待发布（GitHub prerelease）。** 发布前置 = 门禁绿 + 项目所有者批准（2026-12-13 已批）。

## ① 一句话

这一版把「登录卡」这条线修到了底层：**上游不再每个请求新建一条 TCP+TLS**（0.84 s → 0.28 s），
并且**可以经 SOCKS5 中转**出网（直连 6.6 KB/s → 242 KB/s）；另外把未上架战备补录并进了一键解锁。

## ② 新增能力

**1) 未上架战备补录并入「一键解锁」**

- 打开 `inventory.unlock_all` 就自动带上「服务端目录里没有、客户端战备行却已存在」的内容，
  不再需要手写 profile 的 `items.add`。
- 数据表 `data/catalogs/unreleased_stratagems.json`（本 build = BUZZARD 全族 9 条），
  每条带 `inject` 与 `why` —— **不能出卡的也写清原因**。
- 实机证据：9 条目录行 + 9 行库存全部注入成功，军械库 OFFENSIVE 22 → 27，出 5 张卡。
  出卡门槛已更正为**客户端战备行的 `+0x80`**（不是缺文案）。

**2) 上游连接可经 SOCKS5 中转**

2026-12-12 实测（同一台机器、同一个端点、items = 577 KB）：**直连 53.7–85.7 s（6.6–10.5 KB/s），
经近端跳板中转 2.1–2.3 s（242–263 KB/s），快 25–36 倍。**

- 新增 `engine/relay.py`：SOCKS5 握手（无认证 / RFC 1929 账号密码）。
- 配置三处都认：profile 的 `proxy.socks`、旧 `config.json` 的 `socks`、环境变量 `HD2PROXY_SOCKS`；
  写法 `host:port` / `user:pass@host:port` / `socks5(h)://…`；`""` = 显式直连。
- **失败一律抛 `RelayError`，不静默退回直连** —— 「配了中转却仍然慢」必须能当场查出来。
- `/status` 新增 `route`（`direct` / `socks5://host:port` / `invalid(…)`）；
  配置写错在证书预检之前就以退出码 2 拒绝启动。

**3) 上游连接复用（keep-alive）—— 本版对「登录卡」最直接的修复**

- 实测（引擎本体 + 真实上游，10 个串行小请求）：**每请求 0.84 s → 0.282 s；总 8.4 s → 2.82 s（3.0 倍）**。
- 旧实现写死 `Connection: close` 并**读到 EOF** 判定响应结束 —— 那条路不可能复用；
  改为按 `Content-Length` / `chunked` 成帧（新增 `engine/upconn.py`），响应体原样返回，
  下游 dechunk / 改写逻辑一行未动。
- 连接池 key **不含解析出来的 IP**（该域名是 GSLB、单条 A 记录 TTL 30–90 s，四个后端实测同速）。
- **解析改成按需**：复用连接时连 DoH 都不做（0.372 s → 0.282 s 就来自这一步）。
- 借来的空闲连接被服务器关掉时**只重试一次换新连接**；新连接再失败不重发（防 PUT/POST 重放）。
- `/status` 的 `stats` 新增 `up_new` / `up_reuse`：两个数一眼看出复用有没有生效。

## ③ 修复

- **CRL 端口以证书 CDP 为准**（Error 35 根因）：端口变了自动重签，不再把证书的 CRL 分发点
  与配置写死不一致；系统代理告警不再武断。
- **上游非 2xx 一律留痕**（此前只有 `/Status` 会打一行，consume / Customize PUT / inventory
  的 4xx/5xx 完全静默）。
- **把「流量没进来」和「CA 未受信任」说出来**（GUI 不再一片正常）。
- **单实例闸门**：第二个引擎不能再顶掉 `engine.json`（拿不到就以退出码 4 拒绝启动）。
- **换包伪锁**：`sync_release_area` 整目录改名失败时退回逐子项换位。
- 签名研究用的「请求头 + body」落盘通道（默认关闭，环境变量开启）。

## ④ 验收

- 打包产物：三连验收（TLS / CRL / Status）通过；`/status` 的 `route` 与 `up_new`/`up_reuse` 正常。
- **979 passed**、`GATE=PASS(5/5)`、`check_forbidden` 0 命中。
- 端到端复用证据：3 个客户端请求 → 上游只接受 **1 条** TCP 连接（`up_new=1, up_reuse=2`）。

## ⑤ 边界

- 证书：单域名白名单、仅本机来源、默认不落敏感 body；不碰游戏文件、不进进程内存。
- SOCKS5 中转只是换「怎么建 TCP」，不改任何协议语义；不配 = 完全直连（与旧版一致）。
- 本机自签证书只对本机免 SmartScreen，**对外没有签名增益**。

## ⑥ 升级提示

- 引擎重启即生效；不需要删任何基线/证书文件。
- 想用中转：profile 里加 `"socks": "127.0.0.1:1080"`（或设 `HD2PROXY_SOCKS`），
  启动后看 `/status` 的 `route` 是否变成 `socks5://…`；仍是 `direct` 说明没生效。
- 想确认 keep-alive 生效：`/status` 的 `stats.up_reuse` 应随时间增长，而 `up_new` 基本不涨。
