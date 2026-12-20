# rpc 模块完整文档

固件冻结模块名：`rpc`（旧名 `mdot` 保留为兼容别名，内部 C 模块仍叫 `_mdot`）。

`import rpc` 时会自动读取 `/rpc.json`，首次缺失自动创建，然后启动 HTTP/WS/MQTT 服务。RPC 代码在模块 globals 中执行，因此可以直接使用 `rpc`、`json`、`machine`、`network`、`esp32`、`Midea`/`M`（若 `feature_midea` 已导入）等名字。

## 1. 快速开始

`boot.py`：

```python
import rpc

# 可选：接管 WebSocket 消息
# rpc.ws_handler = lambda data: rpc.ws_send_all(b'echo:' + data)
```

兼容旧代码：`import mdot` 仍可用，内部转发到 `rpc`。

## 2. 配置 API

### `rpc.machine_id()`

返回 `ESP32C3_` + 芯片唯一 ID（MAC）大写十六进制，例如 `ESP32C3_XXXXXXXXXXXX`。

### `rpc.config_get()`

返回当前生效配置字典，不重新读文件。包含：

```python
{
    'path': '/rpc.json',
    'machine_id': 'ESP32C3_XXXXXXXXXXXX',
    'request_topic': '...', 'topic': '...',
    'mqtt_reply_topic': '...', 'reply_topic': '...',
    'brokers': ['host:port', ...], 'broker_list': [...],
    'n_brokers': 3, 'max_brokers': 5,
    'key': '-', 'http_key': '-',
    'http_port': 80, 'http_enable': True,
    'mqtt_enable': True, 'client_id': '...',
}
```

别名：`get_config`、`rpc_config_get`、`get_rpc_config`、`rpc_conf_get`。

### `rpc.config_set(path=None, force_write=False, **ka)`

运行时动态修改配置：

1. 合并更新到当前 `/rpc.json` 文档（保留未知键）
2. 校验配置（broker 格式/数量、端口、key、client_id 等）
3. 写入 `/rpc.json`（临时文件 + rename）
4. 立即热应用：HTTP 端口/key、MQTT broker/topic/client_id
5. 返回新的生效配置字典

别名：`rpc_config_set`、`rpc_config`、`set_config`、`set_rpc_config`、`rpc_conf_set`。

支持的更新键及别名（与 `multi_mqtt/rpc_config.py` 风格对齐）：

| 规范键 | 常用别名 | 说明 |
|---|---|---|
| `broker_list` | `brokers` / `bl` | **完整替换** broker 列表；同时清理 `broker_list_add/del/no` |
| `broker_list_add` | `add_broker` / `add_brokers` / `broker_add` / `badd` / `add` | 追加 broker（按 host:port 去重）；从 `broker_list_del` 中移除 |
| `broker_list_del` | `del_broker` / `del_brokers` / `broker_del` / `bdel` / `del` | 删除 broker（记录到 `broker_list_del`） |
| `request_topic` | `topic` / `t` / `q` / `request` | 设备订阅的请求 topic；会清掉当前机器的 `topic` / `request_topic_map` 覆盖 |
| `mqtt_reply_topic` | `reply_topic` / `rt` | 回包 topic |
| `key` | `http_key` / `k` | HTTP RPC URL 前缀；默认 `-` → `/-<code>`，`k9` → `/k9<code>` 或 `/k9/<code>`；最长 31 字符 |
| `http_port` | `port` | HTTP 端口 1..65535 |
| `http_enable` | - | `true/false` |
| `mqtt_enable` | - | `true/false` |
| `client_id` | `cid` | MQTT client id，1..31 字符 |
| `request_topic_map` | - | `{机器ID: topic}` 映射；传 `None` 删除 |
| `broker_list_no` | - | `rpc_config.py` 的屏蔽表；传 `None` 删除 |

未知键会被忽略（与读取 `rpc.json` 时忽略未知键一致）。`path` 可指定绝对路径配置文件（默认 `/rpc.json`）；`force_write=True` 允许覆盖非法 JSON 的配置文件。

broker 条目格式：`"host"`、`"host:port"`、`"[user:pass@]host:port"`、`["host", 1883]`、`{"host": "...", "port": 1883}`；用户名密码部分忽略（固件 MQTT 仅支持明文 1883、无认证）。

> 当前固件 `MAX_BROKERS = 5`：4 个实测稳定；5 个单次和 10 次连续 RPC 压测稳定；8 个 broker 会因内存/lwIP 缓冲不足导致网络任务长时间阻塞、broker 掉线重连，暂未启用。

### `rpc.reload(path=None)`

重新读取 `rpc.json` 并热应用，返回生效配置。

## 3. 完整示例

### 3.1 HTTP RPC 调用

```bash
# GET /-<code>，默认 key='-'
curl 'http://192.168.1.100/-r=rpc.config_get()'

# 添加 broker（立即生效并保存到 /rpc.json）
curl --get 'http://192.168.1.100/-' \
  --data-urlencode 'r=rpc.config_set(add_broker="192.168.1.20:1883")'

# 修改 key/http_port/mqtt_enable（当前 HTTP 请求仍会正常返回）
curl --get 'http://192.168.1.100/-' \
  --data-urlencode 'r=rpc.config_set(key="k9", http_port=8080, mqtt_enable=False)'

# 之后用新端口和 key
curl --get 'http://192.168.1.100:8080/k9' \
  --data-urlencode 'r=rpc.config_get()'
```

Python：

```python
import requests, urllib.parse
code = "r=rpc.config_set(add_broker='192.168.1.20:1883')"
print(requests.get('http://192.168.1.100/-' + urllib.parse.quote(code), timeout=5).text)
```

### 3.2 MQTT RPC 调用（`client_mqtt.rpc`）

```python
# 查询配置
client_mqtt.rpc('r=rpc.config_get()', t='ESP32C3_XXXXXXXXXXXX', o=6, k=0, mb=6)

# 动态添加 broker，立即生效并持久化
client_mqtt.rpc(
    "r=rpc.config_set(add_broker='192.168.1.20:1883')",
    t='ESP32C3_XXXXXXXXXXXX', o=6, k=0, mb=6)

# 删除 broker
client_mqtt.rpc(
    "r=rpc.config_set(del_broker='test.mosquitto.org:1883')",
    t='ESP32C3_XXXXXXXXXXXX', o=6, k=0, mb=6)

# 完整替换 broker 列表
client_mqtt.rpc(
    "r=rpc.config_set(broker_list=['192.168.1.20:1883', 'broker.emqx.io:1883'])",
    t='ESP32C3_XXXXXXXXXXXX', o=6, k=0, mb=6)

# 修改 topic / reply / client_id / key / port / 开关
client_mqtt.rpc(
    "r=rpc.config_set(request_topic='my/dev', mqtt_reply_topic='my/reply', "
    "key='k9', http_port=8080, http_enable=True, mqtt_enable=True, client_id='c3-001')",
    t='ESP32C3_XXXXXXXXXXXX', o=6, k=0, mb=6)

# 非法 JSON 时强制覆盖
client_mqtt.rpc(
    "r=rpc.config_set(force_write=True, key='-', http_port=80)",
    t='ESP32C3_XXXXXXXXXXXX', o=6, k=0, mb=6)
```

说明：`rpc` 已绑定到 RPC globals，所以可以省略 `import rpc`；等价写法：

```python
client_mqtt.rpc("import rpc;r=rpc.config_set(add_broker='192.168.1.20:1883')", ...)
```

添加 broker 时，未变化的 broker 连接会被保留，不会全部重连；修改 `request_topic` 或 `client_id` 时所有 broker 会重连以重新 SUBSCRIBE。若一次 `config_set` 删除/替换掉当前所有 broker，则本次 MQTT 请求可能收不到回包（建议通过 HTTP 或先 `add_broker` 再切换）。

### 3.3 运行中代码错误

代码执行异常会作为 RPC 错误返回，不会超时：

```python
client_mqtt.rpc('import mqtt;r=dir()', t='ESP32C3_XXXXXXXXXXXX', o=6, k=0, mb=6)
# -> {'ok': False, 'r': None, 'stdout': '', 'error': "ImportError(\"no module named 'mqtt'\",)", ...}

client_mqtt.rpc('r=1/0', t='ESP32C3_XXXXXXXXXXXX', o=6, k=0, mb=6)
# -> {'ok': False, 'error': "ZeroDivisionError('divide by zero',)", ...}
```

如果仍然出现超时，通常不是代码异常，而是：

1. 请求 topic / reply topic / broker 配置不一致；
2. 设备 broker 数量过多（8 个会阻塞网络任务）或公网 broker 抖动；
3. 设备正在执行耗时很长的同步代码（超过 client 超时 `o`）。

建议至少配置一个局域网 broker（如 `192.168.1.20:1883`）用于配置和排障。

## 4. 模块 API 列表

| 成员 | 说明 |
|---|---|
| `machine_id()` | 返回机器 ID `ESP32C3_<MAC>` |
| `config_get()` | 返回当前生效配置 |
| `config_set(**ka)` | 动态修改配置并立即生效、写回 `rpc.json` |
| `reload(path=None)` | 重新读取 `rpc.json` 并热应用 |
| `run(port=None, host=None, wifi=None)` | 手动启动网络任务；`wifi=True` 读取 `/wifi.json` 连接 WiFi |
| `stop()` | 停止网络任务 |
| `stat()` | 运行统计（`free/low/req/err/reap/port/ver/idf/ip/task/lfd/shw/mq/nbr/pend`） |
| `reset_stat()` | 重置统计 |
| `ws_handler` | WebSocket 同步回调，收到 `bytes` |
| `ws_send_all(data)` | 向所有 WebSocket 连接发送 `str`/`bytes` |
| `mqtt_start(topic, brokers, reply_topic=None, client_id=None)` | 启动/重配 MQTT |
| `mqtt_stop()` | 停止 MQTT 并断开 broker |
| `http_config(port, enabled, key)` | 底层 HTTP 配置（一般由 `reload/config_set` 调用） |

## 5. `/rpc.json` 配置示例

```json
{
  "request_topic": "ESP32C3_XXXXXXXXXXXX",
  "mqtt_reply_topic": "sys/device/response",
  "broker_list": [
    "192.168.1.20:1883",
    "broker.emqx.io:1883"
  ],
  "key": "-",
  "http_port": 80,
  "http_enable": true,
  "mqtt_enable": true,
  "client_id": "c3rpc-xxxxxx"
}
```

兼容旧模板（只有 `broker_list_add` 时把它当基础列表）：

```json
{
  "request_topic": "ESP32C3_XXXXXXXXXXXX",
  "broker_list_add": ["broker.mqtt-dashboard.com:1883", "broker.emqx.io:1883"]
}
```

如果同时存在 `broker_list` 与 `broker_list_add`：生效列表 = `broker_list + broker_list_add - broker_list_del`，再应用 `broker_list_no` 屏蔽，最后按 `MAX_BROKERS` 截断。

详细键说明见 [CONFIG.md](CONFIG.md)，架构见 [ARCHITECTURE.md](ARCHITECTURE.md)。
