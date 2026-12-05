# v0.12.1-alpha.1 — 取证能力 + 两条 HTTP 侧定稿结论（2026-12-05）

> 这一版**不加任何"能改游戏"的能力**。它的价值是：把 HTTP 侧能查的都查清、能落盘的都落盘，
> 并把两条结论钉死，避免后来人重复踩。

## ① 新增取证能力（产品侧沉淀）

```
runtime/items_catalog/   运行时 /api/Progression/items 目录落盘（首拉即存，原始字节 + 解析 JSON，sha256 去重）
runtime/customize_dump/  改装响应体落盘（**实际发给客户端**的字节，不是改写前的）
CUSTOMIZE PUT headers:   名字:长度:sha8 指纹日志（不记值、不泄 token）
replay-customize         仅内存保存最近一次 PUT 的完整请求；默认 dry-run（实验已定稿，保留不用于常规用途）
```

配套工具（只读）：`tools/replay_l1.py`、`tools/verify_after_swap.py`、`tools/items_row_diff.py`、
`tools/inventory_row_diff.py`、`tools/customize_body_inspect.py`；换包清单 `docs/OP-swap-runbook.md`。

**从此取"实发 body"不再依赖 `capture`**（`capture` 按内容哈希去重，同内容不会产生新文件，
曾因此让人误判"没落盘"）。

## ② 两条定稿结论

```
items 目录行没有可改装开关
  —— 9 个共同字段全对比；同类武器取值分布显示这些差异在可改装武器里大量共存；
     今日落盘目录（sha 376a6a77）与 11-29 capture **逐字节相同**。

HTTP 侧无法构造/重放改装请求
  —— x-signature = HMAC-SHA256(44 字符 base64) + key_id(4，会话内恒定) + ct(16，每请求变化)；
     逐字节相同的请求 71 秒后重发 → HTTP 422；
     ⇒ 签名覆盖 body 与 ct，服务端对 ct 有时效/一次性校验。
     ⇒ 请求侧改写与重放**均不可行**；唯一用法是"用户在可用页面里改、客户端自己签名发送"。
```

## ③ 边界（与本次结论无关但必须记录）

```
本仓不判断"配件能不能生效" —— 那是数据侧/内存侧的事（另有仓：hd2-kernel-research）。
本仓只保证：抓得到、看得清、不改坏。
```

## 版本规则与状态

- 规则：新增能力走 `feature`（`0.12.0-alpha.3` → **`0.12.1-alpha.1`**）；纯 bug 修只动 `alpha.N`。
- **请求侧 PUT 改写（`customizePut`）保持"保留但默认关"**：它的唯一价值路径已被
  "签名覆盖请求体"堵死（12-02 实测改 body 4/4 被拒，`errorCode 10002026`）。
  代码保留作为记录，**不再作为能力对外**，`experimental.customizePut.enabled` 默认 `false`。
- 测试：**838 passed**（`python -m pytest -q`）。
- 未打 tag 前已完成实机换包验证：`verify_after_swap.py` → PASS 7 / WARN 0 / FAIL 0。

## 致谢/引用

本版结论来自 2026-12-05 的一轮只读取证；原始证据归档在 `evidence/las22-2026-12-05/`（6 份，含 sha256），
推理与判据见 `docs/OP-replay-feasibility.md`、`docs/OP-put-signature-observation.md`、
`docs/OP-items-catalog-las22-diff.md`。
