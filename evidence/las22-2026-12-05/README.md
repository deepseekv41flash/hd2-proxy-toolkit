# evidence：22:19 Customize PUT 持久化（2026-12-05）

这两份是「**服务端不校验附件是否真拥有 + 持久化生效**」的实证，从本机 `%LOCALAPPDATA%`
capture 目录归档进来（那个目录随时可能被清理）。

| 文件 | 大小 | sha256 |
|---|---|---|
| `customize_put_request_187B.json` | 187 B | `c1d26ec416cd3dc299fc41a9dc61c2ad72d674edb4360901c8d6bed66420347a` |
| `customize_get_response_after_put_435B.json` | 435 B | `10e48abd41d87283201a078786410fbc900c691a2c598b04dd3970d229e6c13d` |

## 采集索引（原始 `captures/index.txt`）

```
20261205T141915Z	REQ PUT	/api/Progression/Items/Customize/v2	187	65e28d403306c269a5d16ec26e038ffadb745f655c0cc36dfd44f279e899adf5
20261205T141916Z	/api/Progression/Items/Customize/v2	435	10e48abd41d87283201a078786410fbc900c691a2c598b04dd3970d229e6c13d	json
```

## 时间线

```
22:19:15  REQ PUT /api/Progression/Items/Customize/v2  187 B
22:19:16  GET 同路径（**改写前**上游原始响应）435 B —— LAS-22 已带新预设
```

## 请求体（187 B，客户端自己签名，原样）

```json
{"mixId":2112173638,"modes":[0,0,2,0],"activeIndex":0,
 "customizations":[{"index":0,"slots":[3207983096,3885038159,2163992125,3596468569,1393691251,0,0,0]}]}
```

## 16 秒后的 GET（节选：LAS-22）

```json
{"mixId32":2112173638,"modes":[0,0,2,0],"activeIndex":0,
 "customizations":[{"index":0,"slots":[3207983096,3885038159,2163992125,3596468569,1393691251,0,0,0]}]}
```

之前（12-02 起）LAS-22 一直是 `"customizations": []`。

## slot 值解码

| 十进制 | 十六进制 | 说明 |
|---|---|---|
| 3207983096 | `0xBF35EFF8` | 内存侧临时注册的附件（服务端照样接受） |
| 3885038159 | `0xE790FA4F` | 同上 |
| 2163992125 / 3596468569 / 1393691251 | — | 既有值 |

> 注意：这次 PUT 是**客户端自己发**的（签名天然有效），因此**不能**证明"我们能自己发"；
> 它证明的是"服务端接受这种写入并持久化"。
