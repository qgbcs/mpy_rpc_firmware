# `/rpc.json` 配置参考

固件在 `import rpc` 时读取 `/rpc.json`；文件不存在会自动创建默认模板。

- 未知键忽略
- 文件存在但 JSON 非法：打印 `[rpc] rpc.json: ...`，降级为 HTTP 默认配置（port=80、key=`-`、http_enable=true）且 `mqtt_enable=false`，不阻塞启动
- 可通过 `rpc.config_set(**ka)` 动态修改并写回（保留未知键），或 `rpc.reload()` 重新读取

## 默认模板

```json
{
  "request_topic": "ESP32C3_XXXXXXXXXXXX",
  "mqtt_reply_topic": "sys/device/response",
  "broker_list": [
    "broker.mqtt-dashboard.com:1883",
    "broker.emqx.io:1883",
    "test.mosquitto.org:1883"
  ],
  "key": "-",
  "http_port": 80,
  "http_enable": true,
  "mqtt_enable": true,
  "client_id": "c3rpc-xxxxxx"
}
```

`ESP32C3_XXXXXXXXXXXX` 由 `rpc.machine_id()` 生成：`ESP32C3_` + `machine.unique_id()`（6 字节 MAC）大写十六进制；`client_id` 默认 `c3rpc-` + MAC 后 6 位小写。

## 支持的键

| 键 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `request_topic` | string | 机器 ID | 设备订阅的请求 topic；优先级低于 `topic` / `request_topic_map` |
| `topic` | string | - | `request_topic` 的别名，优先级更高 |
| `request_topic_map` | object | - | `{机器ID 或 MAC: topic}`，按当前机器命中时优先级最高 |
| `mqtt_reply_topic` | string | `sys/device/response` | 回包 topic |
| `reply_topic` | string | - | `mqtt_reply_topic` 的兼容别名 |
| `broker_list` | array | 3 个公共 broker | 基础 broker 列表 |
| `broker_list_add` | array | - | 追加 broker（有 `broker_list` 时合并；只有它时作为基础列表，兼容旧模板） |
| `broker_list_del` | array | - | 删除 broker（按 host:port 匹配） |
| `broker_list_no` | object | - | `rpc_config.py` 的屏蔽表，`{"host:port": ["server"/"device"]}` |
| `key` / `http_key` | string | `-` | HTTP RPC URL 前缀，最长 31 字符 |
| `http_port` | int | `80` | HTTP 监听端口 1..65535 |
| `http_enable` | bool | `true` | 是否启动 HTTP/WS |
| `mqtt_enable` | bool | `true` | 是否启动 MQTT |
| `client_id` | string | `c3rpc-<mac6>` | MQTT client id，1..31 字符 |

## broker 规则

- 条目支持 `"host"`、`"host:port"`、`"[user:pass@]host:port"`、`["host", 1883]`、`{"host": "...", "port": 1883}`；默认端口 1883；用户名密码忽略（仅明文 1883、无认证）
- 生效顺序：
  1. 基础列表：有 `broker_list` 用它；否则有 `brokers` 用它；否则只有 `broker_list_add` 时把 `broker_list_add` 当基础列表（兼容旧模板）；都没有用默认 3 个公共 broker
  2. 若基础列表不是来自 `broker_list_add`，再合并 `broker_list_add`
  3. 去掉 `broker_list_del`
  4. 应用 `broker_list_no` 屏蔽
  5. 去重，超过 `MAX_BROKERS`（当前 5）截断并打印警告；`config_set` 显式超过 5 会直接报错
- 当前 `MAX_BROKERS=5`：4 个稳定；5 个优化后可连续 10 次 RPC 压测；8 个暂未启用（内存/lwIP 缓冲不足）

## HTTP key 规则

- `key="-"`（默认）：`/-<code>`，兼容旧 `mdot.py`
- `key="abc"`：`/abc<code>` 或 `/abc/<code>`
- 最长 31 字符；`key` 会写入 `_active_key` 并立即影响 URL 匹配

## 动态修改示例

```python
# 追加 broker（立即生效并写回 /rpc.json）
r = rpc.config_set(add_broker='192.168.1.20:1883')

# 删除 broker
r = rpc.config_set(del_broker='test.mosquitto.org:1883')

# 完整替换
r = rpc.config_set(broker_list=['192.168.1.20:1883', 'broker.emqx.io:1883'])

# 修改 key / port / 开关
r = rpc.config_set(key='k9', http_port=8080, mqtt_enable=False)

# 修改 topic / reply
r = rpc.config_set(request_topic='my/dev', mqtt_reply_topic='my/reply')

# 非法 JSON 强制覆盖
r = rpc.config_set(force_write=True, key='-', http_port=80)

# 查看当前生效配置
print(rpc.config_get())
```

说明：

- `config_set` 写回时保留文件中未知键；写临时文件后 rename；应用失败会尝试回滚文件
- 修改 `http_port` / `http_enable` / `key`：当前 HTTP 请求会正常返回，随后按新配置监听
- 修改 broker：未变化的 broker 连接保留；删除/替换的 broker 断开；新增 broker 连接
- 修改 `request_topic` / `client_id`：所有 MQTT broker 会重连并重新 SUBSCRIBE
- 如果一次 `config_set` 把当前所有 broker 都替换/删除，本次 MQTT 请求可能收不到回包，建议通过 HTTP 操作或先加后删
