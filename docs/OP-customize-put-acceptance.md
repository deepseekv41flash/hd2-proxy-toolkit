# 操作清单：读 LAS-22「Extended 散热器」的 FIRE LIMIT（响应侧注入，v0.12.0-alpha.2）

> 面向使用者。本次只做一件事：让客户端**读到** Extended 的配件槽，看面板数字变成多少。
> **不写服务端、不改请求**（请求体有消息签名，改了会被服务端拒绝，见文末附记）。
> 全程只用**测试号**。改的是"客户端这一次读到的值"，重启后会回落到服务端真实值。

---

## 0. 前置（1 分钟）

- [ ] 登录的是**测试号**（不是主号）。
- [ ] 引擎已按下面第 2 步的配置重启过（配置改完不重启不生效）。
- [ ] 游戏**完全退出**（读配置在进游戏时发生）。

---

## 1. 配置（引擎侧，一次性）

文件：`%LOCALAPPDATA%\HD2ProxyStudio\profiles\default.json`

在这个 JSON 的**顶层**，把 `experimental` 段设成下面这样（注意 `customizePut` 要**关掉**：

```json
"experimental": {
  "customizePut": { "enabled": false, "edits": [] },
  "customize": {
    "enabled": true,
    "edits": [
      { "mixId": 2112173638, "slots": { "4": 1023838150 }, "createIfMissing": true }
    ]
  }
}
```

三个数各是什么：

| 字段 | 值 | 含义 |
|---|---|---|
| `mixId` | `2112173638` | LAS-22 的武器 id |
| `slots` 的 key | `4` | **0-based 数组下标**，`4` = 散热器（不是"第 5 槽"的人读编号） |
| `slots` 的 value | `1023838150` | **Extended Heatsink** 的 optionId（`0x3D0687C6`） |

改完把 `default.json` 存盘，然后**重启引擎**（GUI「停止引擎」→「启动引擎」，或关掉进程再起）。

---

## 2. 验证改写已生效（引擎侧，不用开游戏）

引擎日志里应出现一条（客户端每次拉改装数据时都会打）：

```
CUSTOMIZE plan applied to mixId(s) 2112173638
```

若没有这条，说明客户端还没拉过 `/api/Progression/Items/Customize/v2`，或开关没打开。

---

## 3. 读面板

1. 启动游戏 → 用**测试号**登录；
2. 进**军械库** → 选中 **LAS-22**；
3. 读右下角面板的 **`FIRE LIMIT`** 数字。

起点（不改写时）是 **004**。

| 显示 | 结论 |
|---|---|
| **≠ 004** | 改写生效，这个数就是 **Extended 的 FIRE LIMIT**；若为 **007** 则"秒制"假设成立 |
| **003 / 005** 等 | 不是秒制，而是"起始散热器数"那套口径 |
| **004**（没变） | 改写没被客户端采用：先查引擎日志有没有 `CUSTOMIZE plan applied to mixId(s) 2112173638` |

> 本次是**显示注入**，服务端记录不变；重启游戏后会回到 004（这是预期，不是 bug）。

---

## 4. 收尾

1. 把 `experimental.customize.enabled` 改回 `false`（或整段删掉）→ 重启引擎；
2. 恢复清单：`default.json` 备份是 `default.json.bak-20261202-customizePut`；
3. 结果请发回：面板数字 + 引擎日志里 `CUSTOMIZE plan applied` 那一行。

---

## 附记 A：为什么不是"写服务端"（请求侧已被证伪）

2026-12-02 实机：测试号触发 4 次 `PUT /api/Progression/Items/Customize/v2`，
我们的改写逻辑按设计执行（只改槽 4），但服务端 4 次都回：

```json
{"errorCode":10002026,"message":"The message signature is missing or invalid"}
```

⇒ 后端对**请求体**做消息签名校验，改 body 必然失效（不是 optionId 校验，也不是触发问题）。
要改请求内容必须持有签名密钥 —— 超出 HTTP 层能力。该功能代码保留但**默认关、不作为能力对外**。

## 附记 B：`modes` 字段是什么（已更正）

`modes` **不是**"射击模式"，是**瞄具倍率 / 配件选项**一类的东西（2026-12-02 用户更正）。
实测 `modes:[0,0,0,0] → [0,0,1,0] → [0,0,2,0]` 是**调瞄具倍率**触发的写入。

**待查**：`modes[i]` 与配件槽的对应关系（`activeIndex` 大概是"当前激活的预设组"）。
手上有 42 份真实记录（多把武器 × 多个取值），可离线交叉推断，不必靠猜。

## 附记 C：触发一次写入怎么做（若将来重启请求侧研究）

按实测顺序：**调瞄具倍率**（会产生 modes-only PUT，最可靠）→ 军械库选中/查看 → 带武器进一次任务后返回。
