# 操作清单：读 LAS-22「Extended 散热器」的 FIRE LIMIT（响应侧注入，v0.12.0-alpha.2）

> 面向使用者。本次只做一件事：让客户端**读到** Extended 的配件槽，看面板数字变成多少。
> **不写服务端、不改请求**（请求体有消息签名，改了会被服务端拒绝，见文末附记）。
> 全程只用**测试号**。改的是"客户端这一次读到的值"，重启后会回落到服务端真实值。

---

## 0. 前置（1 分钟）

- [ ] 登录的是**测试号**（不是主号）。
- [ ] 引擎已按下面第 2 步的配置重启过（配置改完不重启不生效）。
- [ ] 游戏**完全退出**。★ 客户端**每局只拉一次** `/api/Progression/Items/Customize/v2`（会话开始约 +19 s），
      引擎配置改了**必须重启游戏**才生效；游戏比引擎早启动的那一局已经拉过数据，注入对它无效。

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
      { "mixId": 2112173638, "slots": { "4": 968619308 }, "createIfMissing": true }
    ]
  }
}
```

三个数各是什么：

| 字段 | 值 | 含义 |
|---|---|---|
| `mixId` | `2112173638` | LAS-22 的武器 id |
| `slots` 的 key | `4` | **0-based 数组下标**，`4` = 散热器（不是"第 5 槽"的人读编号） |
| `slots` 的 value | `968619308` | **`Laser Heatsink (Blaster). Improved Heatcapacity`** 的 optionId |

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

## 附记 B：`modes` / `slots` 是两个正交轴

**`modes[i]` = 武器「模式轮盘」第 i 格当前选中的选项索引**（用户口径，2026-12-02 更正）。
轮盘格子上可以绑不同的选择器，目前确认三种：

1. **射击模式**（FireMode 枚举，7 档）
2. **瞄具倍率**
3. **弹种**（ammo type，dl_bin 路线有涉及）

所以"`modes[2]` 是瞄具倍率档位"这种说法**只对 LAS-22 这一格成立**（它这一格绑的是倍率），
不是 `modes` 的定义。

**`slots[]` 与 `modes[]` 互不相干**：`slots[i]` = 第 i 个配件槽**已装上的 optionId**；
`modes[i]` = 第 i 个轮盘格**当前选中的档位索引**。两者是正交的两条轴，不存在 `modes[i] ↔ slots[i-1]`
的对应关系（54 把武器离线交叉验证：不成立）。

支撑材料（仅作现象，不作定义）：54 把武器的记录里 `modes[2]` 在多把武器上取 2；LAS-22 调倍率时
只有 `modes[2]` 在 `0→1→2` 变化 ⇒ **第 3 格常见绑定是瞄具倍率**。
（更正：`3866352840` 不是 LAS-22 的模板 —— 它是 **LAS-5 SCYTHE** 的别名实体，两者除 key 外逐字节相同；
它的 slot[4] 属 `Laser Heatsink. Medium` 族，与 LAS-22 的族不同，不可混用。）
其余三位绑什么（射击模式/弹种/其它）逐武器不同，待查。

## 附记 C：触发一次写入怎么做（若将来重启请求侧研究）

按实测顺序：**调瞄具倍率**（会产生 modes-only PUT，最可靠）→ 军械库选中/查看 → 带武器进一次任务后返回。

## 附记 D：FIRE LIMIT 的离线口径（供对照，来源：离线数据推导）

`FIRE LIMIT = ceil(+0x7C / +0x78)`，其中两个散热器实测双向吻合：

| 散热器 | `+0x7C` | `+0x78` | `ceil` | 面板实测 |
|---|---|---|---|---|
| Standard | 100 | 30 | **4** | 004 ✓ |
| Rapid | 100 | 50 | **2** | 002 ✓ |

三个散热器 delta 里尚未归属的那块是 `+0x78 = 14.5`、`+0x7C = 100`
⇒ **Extended 预测 `ceil(100 / 14.5) = 007`**。

若实测不是 007，先不要改数据结论 —— 那说明"块归属"错了，而不是公式错了（按离线侧约定）。

## 附记 E：LAS-22 的散热器族（离线解码，2026-12-02）

LAS-22（mixId32 `2112173638` = `0x7DE53646`）用的是 **`Laser Heatsink (Blaster)`** 族，族内三个选项：

| 族内选项 | optionId | 说明 |
|---|---|---|
| Standard | `1393691251` | **LAS-22 当前装的就是这个**（面板 004） |
| **Improved Heatcapacity** | **`968619308`** | 本次注入用的就是它（用户口中的"Extended"：更长持续射击 / 更慢过热） |
| Improved Cooldown | `2276900410` | 另一种取舍 |

⚠ **族归属尚未定论**：早前"LAS-22 只能装 (Blaster) 族"的说法**可能过强** ——
`generated_entities` 里存在武器默认配装记录，且已见到
`5:(Charge). Extended Heatsink` 与 `5:(Blaster). Improved Heatcapacity` 两种写法并存
（即散热器族**不一定被激光核心锁死**）。
因此 `Extended（1450370231，(Charge) 族）` 对 LAS-22 是否合法，**要以游戏内菜单实际显示为准**（见附记 G）。
本清单早前版本用 `1023838150`（(Charge).Rapid）已改为 `968619308`（(Blaster).ImpHeatcap）——
这是"当前可确认属于该族"的选项，不代表其它族不可用。

## 附记 F：本次的预测与判据（可判别真假）

已知：LAS-22 现在装 `(Blaster).Standard`，面板 **004**；FIRE LIMIT = `ceil(capacity / heat_per_s)`，
Standard 的 `ceil(100 / 25.0) = 4` ✓。三块热参数（离线 `entity_deltas` 直读）：

| 块 | spares | heat/s | cool/s | shot | capacity | f5 | f6 |
|---|---|---|---|---|---|---|---|
| @0x2AD38 | 5/5 | **15.0** | 7.5 | 2.0 | 100 | 300 | 500 |
| @0x2AE92 | 9/9 | **50.0** | 15.0 | 2.0 | 100 | 200 | 50 |
| @0x2AFF0 | 6/6 | **25.0** | 15.0 | 2.0 | 100 | 300 | 100 |

（`ceil(100/25)=4` 对上 004、`ceil(100/50)=2` 对上 002，两块自洽；`ceil(100/15)=6.67→7`。）

| 注入 `968619308`（ImpHeatcap）后显示 | 含义 |
|---|---|
| **007** | ImpHeatcap = **heat/s 15.0** 那块 ⇒ 公式与归属都成立 |
| **002** | ImpHeatcap = **heat/s 50.0** 那块 ⇒ 归属反了 |
| **004**（没变） | 先查附记 H 第 ② 条：dump 里 `slots[4]` 是否真是 `968619308`。**若是** ⇒ ImpHeatcap 的 heat/s 也是 **25.0**（与 Standard 同值，三块不在同一族）—— 这是有价值的信息，报回来。 |
| 其它值 | 三块热参数不属于该族 ⇒ 公式或归属需重来（先别改数据结论，报回来） |

## 附记 G：请顺手抄一下游戏里的显示名

进场后请在 **LAS-22 的散热器菜单**里把三个选项的**显示名**抄下来。
上表的族名 `(Blaster)` 是从数据表反解的内部名，游戏里可能显示成 "Extended" / "Heat Capacity" / "Cooldown" 之类 ——
术语需要和界面口径对齐。

## 附记 H：证据以文件为准（三条缺一不可）

1. 引擎日志：`CUSTOMIZE plan applied to mixId(s) 2112173638`
2. **改写后实际发给客户端的响应体**落盘：`%LOCALAPPDATA%\HD2ProxyStudio
untime\customize_dump\customize_<时间>_+N.json`
   —— 里面 `mixId32: 2112173638` 那条的 `customizations[0].slots[4]` 必须等于注入值
3. 客户端是否接受（面板数字变化）

> 别看日志行就下结论：请求侧那次就是"日志说改了、服务端拒了"。
