# evidence：Customize PUT 持久化 + 请求头观测（2026-12-05）

从本机 `%LOCALAPPDATA%\HD2ProxyStudio\captures\` 归档（那个目录随时可能被清理）。

| 文件 | 大小 | sha256 |
|---|---|---|
| `customize_get_response_after_put_2233_620B.json` | 620 B | `ffdcf8a369bc44d6d3ae8760a626249fb29397e134c2d0b98734dce445c75f6b` |
| `customize_get_response_after_put_435B.json` | 435 B | `10e48abd41d87283201a078786410fbc900c691a2c598b04dd3970d229e6c13d` |
| `customize_put_request_187B.json` | 187 B | `c1d26ec416cd3dc299fc41a9dc61c2ad72d674edb4360901c8d6bed66420347a` |
| `customize_put_request_2233_213B.json` | 213 B | `61a7bfd9e5a617aa5a4004553711cd49e9175308be08aad0f8deb4e98dd89e48` |

## 采集索引（原始 `captures/index.txt`）

```
20261205T141915Z	REQ PUT	/api/Progression/Items/Customize/v2	187	65e28d403306c269a5d16ec26e038ffadb745f655c0cc36dfd44f279e899adf5
20261205T141916Z	/api/Progression/Items/Customize/v2	435	10e48abd41d87283201a078786410fbc900c691a2c598b04dd3970d229e6c13d	json
20261205T143352Z	REQ PUT	/api/Progression/Items/Customize/v2	213	eed90a783c65f57941661d98eb5c28ee6eaa07f4480cd9df160b4f91023eb623
20261205T143353Z	/api/Progression/Items/Customize/v2	620	ffdcf8a369bc44d6d3ae8760a626249fb29397e134c2d0b98734dce445c75f6b	json
```

## 事件一（22:19）：服务端不校验附件真拥有 + 持久化生效

- `customize_put_request_187B.json`：客户端 PUT，`slots=[3207983096(0xBF35EFF8),3885038159(0xE790FA4F),...]`；
- `customize_get_response_after_put_435B.json`：16 秒后的 GET（**改写前**）已返回同一预设；
- 之前（12-02 起）LAS-22 是 `customizations: []` ⇒ 写入 + 持久化都成立。

## 事件二（22:33）：带请求头的真实 PUT（用于签名方案定型）

- `customize_put_request_2233_213B.json`：`mixId=2852344585`，8 槽全有值；
- `customize_get_response_after_put_2233_620B.json`：紧随其后的 GET（**改写前**），该武器返回相同 slots ⇒ 200 并持久化；
- 同一时刻引擎打出头指纹（**只有名字/长度/哈希，无原值**）：

```
x-signature:44  key_id:4  ct:16  authorization:44  host:35  user-agent:72
accept:16  accept-encoding:4  accept-language:5  content-type:16  content-length:3
```

> 说明：这些 PUT 都是**客户端自己签名**发出的，故"被接受"不能证明"我们能自己发"。
> 自造/重放的结论见 `docs/OP-replay-feasibility.md`（L1 重放 71s 后被 422 拒）。

## 事件三（22:36）：第二个指纹样本（判定 ct 是否每请求变化）

- `customize_put_request_2236_178B.json`：`mixId=3428996225`，slots `[2689711979,1485903299,2489864848,4116140902,0,0,0,0]`；
- `customize_get_response_after_put_2236_770B.json`：紧随其后的 GET（改写前），该武器返回相同 slots ⇒ 同样被接受并持久化；
- 与 22:33 那次逐头对比：**`ct` 变化、`x-signature` 变化、`content-length` 变化**；
  **`key_id` / `authorization` / 其余头全部不变** ⇒ `ct` 是每请求变化的量（时间戳/nonce 坐实）。
