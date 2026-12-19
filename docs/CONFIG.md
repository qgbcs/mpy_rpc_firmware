# `/rpc.json` 配置参考

固件在 `import mdot` 时读取文件系统根目录 `/rpc.json`。

- 文件不存在：自动创建默认模板（见下）
- 文件存在但 JSON 非法：打印 `[mdot] rpc.json: ...`，降级为 HTTP 默认配置（port=80, key=`-`, http_enable=true）且 `mqtt_enable=false`
- 未识别的键：忽略（不会报错）
- 只使用 HTTP/MQTT 相关键；项目 `rpc.json` 里的 `aliyun_log`、`pty`、`publish_apk`、`pub_key` 等均忽略

## 默认模板（首次运行自动创建）

```json
{
  "mqtt_enable": true,
  "client_id": "c3rpc-7b87b4",
  "request_topic": "ESP32C3_XXXXXXXXXXXX",
  "mqtt_reply_topic": "sys/device/response",
  "key": "-",
  "broker_list_add": [
    "broker.mqtt-dashboard.com:1883",
    "broker.emqx.io:1883",
    "test.mosquitto.org:1883"
  ],
  "http_port": 80,
  "http_enable": true
}
```

`ESP32C3_XXXXXXXXXXXX` 由 `mdot.machine_id()` 生成：`ESP32C3_` + `machine.unique_id()`（6 字节 MAC）大写十六进制；`client_id` 默认 `c3rpc-` + MAC 后 6 位小写。

## 键列表

### MQTT

| 键 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `mqtt_enable` | bool | `true` | 是否启动 MQTT RPC；`false` 时断开且不建立 broker 连接 |
| `request_topic` | string | 机器 ID | 订阅的请求 topic；值为 `=` 或空时视为未配置 |
| `topic` | string | - | `request_topic` 别名，优先级更高 |
| `request_topic_map` | object | - | `{机器ID: topic}`，兼容项目 `rpc.json`；命中时优先级最高 |
| `mqtt_reply_topic` | string | `sys/device/response` | 请求缺少 `reply_topic` 时的回包 topic |
| `reply_topic` | string | - | `mqtt_reply_topic` 别名 |
| `broker_list_add` | array | 公共 broker×3 | 条目 `[user:pass@]host[:port]`，默认端口 1883；用户名密码部分忽略 |
| `broker_list` / `brokers` | array | - | `broker_list_add` 别名；支持 `"host:port"`、`["host", 1883]`、`{"host": "...", "port": 1883}` |
| `broker_list_del` | array | - | 删除匹配的 broker（按 `host:port`，host 不区分大小写） |
| `broker_list_no` | object | - | 如 `{"host:1883": ["server"]}`；列表含 `server` 或 `device` 时屏蔽该 broker |
| `client_id` | string | `c3rpc-<mac6>` | MQTT client id，最长 31 字符 |

broker 解析规则：

- 字符串先去掉 `scheme://` 与 `user:pass@` 前缀，再解析 `host:port`（无端口默认 1883）
- 最多取前 3 个（`MDOT_MAX_BROKERS=3`）
- 只支持明文 1883，不支持 TLS/认证

topic 解析优先级：

1. `request_topic_map[machine_id]`（也尝试匹配去掉 `ESP32C3_` 前缀的 MAC 十六进制）
2. `topic`
3. `request_topic`（忽略空值与 `=`）
4. `machine_id()`

### HTTP / WebSocket

| 键 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `http_enable` | bool | `true` | 是否启动 HTTP/WS 监听 |
| `http_port` | int | `80` | 监听端口 1–65535，非法值回落 80 |
| `key` | string | `-` | RPC URL 前缀，最长 31 字符；空/非法回落 `-` |
| `http_key` | string | - | `key` 别名 |

`key` 语义：

- `key="-"`（默认）：`/-<代码>`，兼容旧 `mdot.py`
- `key="abc"`：`/abc<代码>` 或 `/abc/<代码>`
- `/<key>` 后的内容做 URL 解码后交给 exec；空代码等价 `r=stat()`
- 不带 key 前缀的路径走静态文件（`/` → `/index.html`），`/token` 与 `/ws` 固定路径不受 key 影响

### 布尔值兼容

`http_enable` / `mqtt_enable` 接受 JSON 布尔值，也兼容 `0/1` 与字符串 `"true"/"false"/"on"/"off"/"yes"/"no"`。

## 与项目 `rpc.json` 的兼容性

| 项目 `rpc.json` 键 | 固件处理 |
|---|---|
| `request_topic` | 支持 |
| `request_topic_map` | 支持（按机器 ID 查找） |
| `broker_list_add` | 支持 |
| `broker_list_del` | 支持 |
| `broker_list_no` | 支持（按 `server` / `device` 屏蔽） |
| `mqtt_reply_topic` | 支持 |
| `pub_key` | 忽略（暂未实现 ECDSA 验签） |
| `basic_auth` / HTTP 别名 | 忽略（暂未实现） |
| 其他业务键（`aliyun_log`、`pty`、`publish_apk` 等） | 忽略 |

## 示例

### 自定义 HTTP 端口与 key

```json
{
  "http_port": 8080,
  "key": "k9",
  "http_enable": true,
  "mqtt_enable": false,
  "request_topic": "ESP32C3_XXXXXXXXXXXX"
}
```

访问 `http://192.168.1.150:8080/k9r=1+1`；旧的 `/-r=1+1` 不再作为 RPC，按静态文件处理返回 404。

### 仅 MQTT，关闭 HTTP

```json
{
  "http_enable": false,
  "mqtt_enable": true,
  "request_topic_map": {"ESP32C3_XXXXXXXXXXXX": "my/device/req"},
  "broker_list_add": ["broker.emqx.io:1883"],
  "mqtt_reply_topic": "sys/device/response"
}
```

### 两者都关闭

```json
{"http_enable": false, "mqtt_enable": false}
```

不启动网络任务，不占用任务栈与 socket。

## 热加载

通过任意 RPC 通道执行：

```python
import mdot; r = mdot.reload()
```

会重新读取 `/rpc.json` 并应用 HTTP 端口/key 与 MQTT 配置；HTTP 监听端口变化会自动关闭旧 listener 并重新绑定。
