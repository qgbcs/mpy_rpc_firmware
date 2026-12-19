# mpy_rpc_firmware

ESP32-C3 / MicroPython v1.29.0 固件内置 **HTTP + WebSocket + MQTT RPC**（C 模块 `_mdot` + 冻结 Python shim `mdot`），用于替代原来的 `mdot.py`（asyncio 版本），把 HTTP/WS/MQTT 服务固化进固件，显著降低 Python 堆占用。

- MicroPython：`v1.29.0`（ESP32-C3，ESP-IDF `v5.5.2`）
- 板型：`ESP32_GENERIC_C3`
- 配置文件：`/rpc.json`（首次运行自动创建，兼容项目 `rpc.json` 中 HTTP/MQTT 相关键，未知键忽略）
- 默认 MQTT topic：设备机器 ID（`ESP32C3_<MAC>`），可通过 `request_topic` / `topic` / `request_topic_map` 配置
- 可配置：`http_enable`、`mqtt_enable`、`http_port`、`key`（HTTP RPC URL 前缀）、`broker_list_add` 等

详细说明：

- 配置项完整参考：[docs/CONFIG.md](docs/CONFIG.md)
- 设计架构：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)

## 快速开始

### 1. 一键编译

在 Linux（或 WSL）中执行：

```bash
./build.sh
# 或
python3 build.py
```

`build.py` 会自动完成：

1. 检查/安装系统构建依赖（Debian/Ubuntu + root 时自动 apt 安装）
2. 克隆 MicroPython `v1.29.0`（`~/.cache/mpy_rpc_firmware/micropython`）
3. 克隆 ESP-IDF `v5.5.2` 及其子模块，并执行 `./install.sh esp32c3`（首次）
4. 复制 `src/mod_mdot.c`、`src/mod_mdot.h`、`src/mdot.py`
5. 自动打补丁：`ports/esp32/esp32_common.cmake`、`ports/esp32/main.c`
6. 编译 `mpy-cross` 与 `ports/esp32`，输出：
   `prebuilt/ESP32_GENERIC_C3_mdot_v1.29.0.bin`

常用参数：

```bash
# 复用已有 MicroPython / ESP-IDF 目录，跳过工具安装
python3 build.py --mp-dir /root/mp --idf-dir /root/esp-idf --skip-install --jobs 16

# 自定义环境缓存目录 / 清理重建
python3 build.py --workdir /data/mpy_rpc_build --clean

# 指定输出路径
python3 build.py --out /tmp/micropython.bin
```

### 2. 烧写

```powershell
# 仅更新 app（保留 bootloader 与分区表）
C:\QGB\miniforge3\python -m esptool --port COM10 --baud 921600 write-flash 0x10000 `
  prebuilt\ESP32_GENERIC_C3_mdot_v1.29.0.bin
```

彻底 clean（会清空 FAT 文件系统）：

```powershell
# 先擦除，再刷官方 v1.29.0 bin 到 0x0（提供 bootloader/分区表），
# 最后把本固件 app 刷到 0x10000
python -m esptool --port COM10 --baud 921600 erase-flash
python -m esptool --port COM10 --baud 921600 write-flash 0x0 ESP32_GENERIC_C3-20260824-v1.29.0.bin
python -m esptool --port COM10 --baud 921600 write-flash 0x10000 prebuilt\ESP32_GENERIC_C3_mdot_v1.29.0.bin
```

### 3. 首次运行

设备首次 `import mdot` 时，如果 `/rpc.json` 不存在会自动创建：

```json
{
  "request_topic": "ESP32C3_XXXXXXXXXXXX",
  "mqtt_reply_topic": "sys/device/response",
  "broker_list_add": [
    "broker.mqtt-dashboard.com:1883",
    "broker.emqx.io:1883",
    "test.mosquitto.org:1883"
  ],
  "key": "-",
  "http_port": 80,
  "http_enable": true,
  "mqtt_enable": true,
  "client_id": "c3rpc-xxxxxxxxxxxx"
}
```

其中 `ESP32C3_XXXXXXXXXXXX` 由芯片唯一 ID 生成（见下文“机器 ID”）。

> 安全提示：默认模板使用公共 1883 broker，且固件当前未实现 ECDSA 验签；生产环境请修改 `broker_list_add` / `request_topic` / `key`，或改用自有 broker。

## `/rpc.json` 配置

固件只读取 HTTP/MQTT 相关键，其他键（`aliyun_log`、`pty`、`pub_key` 等）忽略；未知键同样忽略。

| 键 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `request_topic` | string | 机器 ID | MQTT 请求 topic。`=` 或空视为未配置 |
| `topic` | string | - | `request_topic` 的别名，优先级高于 `request_topic` |
| `request_topic_map` | object | - | `{机器ID: topic}`；命中机器 ID 时优先使用（兼容项目 `rpc.json`） |
| `mqtt_reply_topic` | string | `sys/device/response` | 请求未带 `reply_topic` 时的回包 topic |
| `reply_topic` | string | - | `mqtt_reply_topic` 的别名 |
| `broker_list_add` | array | 3 个公共 broker | 条目格式 `[user:pass@]host[:port]`，默认端口 1883；最多取前 3 个 |
| `broker_list` / `brokers` | array | - | `broker_list_add` 的别名；也支持 `["host:port"]` 或 `[["host", 1883]]` |
| `broker_list_del` | array | - | 从 broker 列表删除匹配的 `host:port` |
| `broker_list_no` | object | - | `{"host:port": ["server"]}`：对 `server`/`device` 屏蔽该 broker |
| `key` | string | `-` | HTTP RPC URL 前缀（最长 31 字符）。`-` → `/-<代码>`；`abc` → `/abc<代码>` 或 `/abc/<代码>` |
| `http_key` | string | - | `key` 的别名 |
| `http_port` | int | `80` | HTTP/WS 监听端口（1–65535） |
| `http_enable` | bool | `true` | 是否启动 HTTP/WS 服务 |
| `mqtt_enable` | bool | `true` | 是否启动 MQTT RPC；为 `false` 时不建立 broker 连接 |
| `client_id` | string | `c3rpc-<MAC后6位>` | MQTT client id（最长 31 字符） |

说明：

- `http_enable=false` 时仅关闭 HTTP/WS 监听，MQTT 仍可独立工作；`mqtt_enable=false` 时仅关闭 MQTT。
- 两者都为 `false` 时不启动网络任务（不占用任务栈/socket）。
- JSON 解析失败时降级：HTTP 使用默认 `80` / `-` 启动，MQTT 关闭，并打印 `[mdot] rpc.json: ...`，不影响主流程启动。
- 修改配置后重启生效，也可通过 RPC 调用 `mdot.reload()` 热应用（HTTP 端口/key、MQTT 配置）。
- broker 条目中的用户名/密码部分会被忽略（固件目前只支持明文 1883 无认证 MQTT）。

### 机器 ID

`mdot.machine_id()` 返回：

```
ESP32C3_<芯片 unique_id 大写十六进制>
```

例如 `ESP32C3_6055F97B87B4`。默认 `request_topic` 即该值，`request_topic_map` 也用该值作为 key 查找。

## HTTP / WebSocket API

- `GET /token` → `{"token": ""}`
- `GET /ws` → WebSocket 握手；默认文本/二进制回声；设置 `mdot.ws_handler` 后交给 handler
- `GET /<key><代码>` → 同步 exec 代码，取变量 `r`，非 `str` 返回 `repr`；`text/plain` + CORS
  - 默认 `key="-"`：`/-r=1%2B1` → `2`
  - 空代码（`/-`）等价 `r=stat()`
  - `key="abc"` 时：`/abcr=1+1` 或 `/abc/r=1+1`
- 静态文件：`/` → `/index.html`；其他路径按文件读取（禁止 `..`），分块发送
- 支持 `HEAD`、`OPTIONS`（204 CORS）、404

Python 侧：

```python
import mdot
mdot.ws_handler = lambda data: mdot.ws_send_all(b"echo:" + data)
```

## MQTT RPC 协议

请求 topic 上收到 JSON：

```json
{
  "req_id": "<base>|<ecdsa-sig>",
  "reply_topic": "sys/device/response",
  "code": "r=1+2",
  "timestamp": 1700000000000
}
```

- `req_id` 中的 `|sig` 会被剥离后作为回包 `req_id`
- 相同 `req_id` 去重：保留最近 16 条，TTL 150 秒
- 回包字段：`req_id`、`r`、`stdout`、`ok`、`error`、`server_time`、`server_from`
- 回包广播到所有已 READY 的 broker（最多 3 个明文 1883 broker）
- 支持入站 QoS0 / QoS1（QoS1 回 PUBACK）
- 30 秒发送 PINGREQ，10 秒未收 PINGRESP 或 90 秒无收包重连；退避 1s→30s
- `server_time` 为设备 RTC 换算的 Unix 毫秒（MicroPython 2000 纪元 + 946684800）。设备未 NTP 对时，当前等于 2000-01-01 + 运行时长；如需真实时间请自行 NTP 同步

## Python API

`import mdot` 会自动读取 `/rpc.json` 并启动服务，暴露：

| 函数/属性 | 说明 |
|---|---|
| `mdot.machine_id()` | 返回 `ESP32C3_<MAC>` |
| `mdot.reload()` | 重新读取 `/rpc.json` 并热应用 |
| `mdot.run(port=None, host=None, wifi=None)` | 手动启动；`wifi=True` 时读取 `/wifi.json` 连接 WiFi |
| `mdot.stop()` | 停止网络任务 |
| `mdot.stat()` | 返回运行统计（`free/low/req/err/reap/port/ver/idf/ip/task/lfd/shw/mq/nbr/pend`） |
| `mdot.reset_stat()` | 重置统计 |
| `mdot.ws_handler` | WebSocket 数据回调（同步函数，收到 `bytes`） |
| `mdot.ws_send_all(data)` | 向所有 WebSocket 连接发送（`str`/`bytes`） |
| `mdot.mqtt_start(topic, brokers, reply_topic=None, client_id=None)` | 启动/重配 MQTT |
| `mdot.mqtt_stop()` | 停止 MQTT 并断开 broker |
| `mdot.http_config(port, enabled, key)` | 配置 HTTP 端口/开关/key（由 `reload()` 调用） |

典型 `boot.py` 顺序（BLE 必须先于 WiFi 初始化）：

```python
import gc, time, bluetooth, network, webrepl
ble = bluetooth.BLE(); ble.active(True)
sta = network.WLAN(network.STA_IF); sta.active(True); sta.connect(...)
# 等待 WiFi 连接...
webrepl.start(password='...')
import feature_midea
feature_midea.prepare_ble()
import mdot  # 自动读取 /rpc.json 启动 HTTP/WS/MQTT
```

## 内存实测

测试设备：ESP32-C3，官方 MicroPython v1.29.0 / ESP-IDF v5.5.2。

| 场景 | GC free | IDF free | 总剩余 |
|---|---:|---:|---:|
| 官方 bin，无 py 代码 | 177,040 | 161,184 | 338,224（~330KB） |
| 本固件 clean，无 py 代码 | 177,184 | 148,576 | 325,760（~318KB） |
| 本固件 + BLE + WiFi + webrepl + `feature_midea.mpy` + mdot（无 MQTT） | ~34,000 | ~22,100 | ~56KB |
| 上述全部 + 3 个 MQTT broker READY（`/rpc.json` 默认配置） | ~30,700 | ~18,600 | ~49KB |

- 固件静态 `.bss` 缓冲区约 12.2KB
- 网络任务栈 4096 字节（ESP-IDF `xTaskCreate` 栈深度单位为字节）；HTTP/WS/MQTT 压测后 high-water 约剩 2.1KB
- 静态文件按 2048 字节分块；job 数据缓冲 2048 字节（代码/请求/结果上限约 2KB）

## 已知限制

- 未实现 ECDSA 验签：仅剥离 `req_id` 的 `|sig` 并做 req_id 去重；公共 broker 上请注意 topic 保密或改用自有 broker。
- 仅支持明文 1883 MQTT，不支持 TLS、用户名/密码认证。
- `ws_handler` 为同步函数；旧 `mdot.py` 的 async handler 需适配。
- 不支持热加载 `basic_auth` / HTTP 别名等 `server_http.py` 高级功能（未识别键忽略）。
- 设备时钟未 NTP 对时，`server_time` 为设备 RTC 对应的 Unix 毫秒。

## 目录结构

```
build.py                 # 一键构建（环境准备 + 克隆 + 补丁 + 编译）
build.sh                 # build.py 的 shell 包装
src/mod_mdot.c           # C 模块 _mdot：网络任务、HTTP/WS/MQTT、job 调度
src/mod_mdot.h           # mdot_deinit 声明
src/mdot.py              # 冻结 shim：rpc.json 加载、自动启动、Python API
docs/ARCHITECTURE.md     # 设计架构
docs/CONFIG.md           # rpc.json 配置完整说明
prebuilt/                # 编译产物 bin
```
