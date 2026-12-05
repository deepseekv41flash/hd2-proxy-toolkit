# v0.12.1-alpha.1 — 取证能力 + 两条 HTTP 侧定稿结论（2026-12-05）

> ⚠ **更正（2026-12-06）**：本文件原文里「HTTP 侧无法构造/重放改装请求 ⇒ 均不可行」是**当时的推断**，
> 该推断已被后续实验推翻（自建签名器发同一路径的 PUT 得到 `200`）。
> 现已按「**只留观测、不留推断**」更正：保留"逐字节相同请求 71 s 后重发 → 422"这一观测，
> 结论收窄为"服务端对 `ct` 有时效/复用校验"；**不再断言可行或不可行**。
> 另：本版曾包含一个"重放"入口，**已在 v0.12.1-alpha.2 移除**（本仓只做抓包/取证，不构造、不重放）。
> **另（2026-12-06 补）**：本版文档曾以 **sha8 形式**记录了一个**低熵标识字段**（4 字符），
> 其哈希可被毫秒级暴力反查、效用上等于公布原值；**alpha.2 已改为不记录该值**（只留长度与"是否变化"）。
> **本版发布产物不受影响**：打包输入集只含 `src/`、`data/` 与两个入口脚本，`tools/build_dist.py` 从不引用 `docs/`；
> 该标识从未进入任何已发布 zip。可复验：`python tools/check_forbidden.py --ship-set v0.12.1-alpha.1`（本版与 alpha.2 均 0 命中）。


> 这一版**不加任何"能改游戏"的能力**。它的价值是：把 HTTP 侧能查的都查清、能落盘的都落盘，
> 并把两条结论钉死，避免后来人重复踩。

## ① 新增取证能力（产品侧沉淀）

```
runtime/items_catalog/   运行时 /api/Progression/items 目录落盘（首拉即存，原始字节 + 解析 JSON，sha256 去重）
runtime/customize_dump/  改装响应体落盘（**实际发给客户端**的字节，不是改写前的）
CUSTOMIZE PUT headers:   名字:长度:sha8 指纹日志（不记值、不泄 token）
```

配套工具（只读）：`tools/verify_after_swap.py`、`tools/items_row_diff.py`、
`tools/inventory_row_diff.py`、`tools/customize_body_inspect.py`；换包清单 `docs/OP-swap-runbook.md`。

**从此取"实发 body"不再依赖 `capture`**（`capture` 按内容哈希去重，同内容不会产生新文件，
曾因此让人误判"没落盘"）。

## ② 两条定稿结论

```
items 目录行没有可改装开关
  —— 9 个共同字段全对比；同类武器取值分布显示这些差异在可改装武器里大量共存；
     今日落盘目录（sha 376a6a77）与 11-29 capture **逐字节相同**。

HTTP 侧观测（只记录观测，不作可行性断言）
  —— 请求带一个 44 字符 base64 的签名头（服务端会校验）；另有一个 16 字符的 ct 字段，每请求变化；
     逐字节相同的请求 71 秒后重发 → HTTP 422；
     ⇒ 目前只支持：**服务端对 ct 有时效/复用校验**。
     构造方向本轮**到此为止未能构造成功**（不在本仓推进；不在本仓下任何"可能/不可能"的结论）。
```

## ③ 边界（与本次结论无关但必须记录）

```
本仓不判断"配件能不能生效" —— 那是数据侧/内存侧的事（另有仓：hd2-kernel-research）。
本仓只保证：抓得到、看得清、不改坏。
```

## 版本规则与状态

- 规则：新增能力走 `feature`（`0.12.0-alpha.3` → **`0.12.1-alpha.1`**）；纯 bug 修只动 `alpha.N`。
- **请求侧 PUT 改写（`customizePut`）保持"保留但默认关"**：12-02 实测改 body 会被服务端拒
  （`errorCode 10002026`）；本仓不具备签名能力，因此该项**不对外、不作为能力**，
  `experimental.customizePut.enabled` 默认 `false`。
- 测试：**838 passed**（`python -m pytest -q`）。
- 未打 tag 前已完成实机换包验证：`verify_after_swap.py` → PASS 7 / WARN 0 / FAIL 0。

## 致谢/引用

本版结论来自 2026-12-05 的一轮只读取证；原始证据归档在 `evidence/las22-2026-12-05/`（6 份，含 sha256），
推理与判据见 `docs/OP-replay-feasibility.md`、`docs/OP-put-signature-observation.md`、
`docs/OP-items-catalog-las22-diff.md`。
