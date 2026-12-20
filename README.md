# mpy_rpc_firmware

ESP32-C3 / MicroPython v1.29.0 固件内置 **HTTP + WebSocket + MQTT RPC**（C 网络模块 + 冻结 Python 模块 `rpc`），把 HTTP/WS/MQTT 服务固化进固件，降低 Python 堆占用。

- 首次运行自动创建 `/rpc.json`
- 默认 topic 自动取机器 ID：`ESP32C3_<MAC>`
- 支持 `request_topic` / `topic` / `request_topic_map`、`mqtt_reply_topic`、`broker_list` / `broker_list_add` / `broker_list_del` / `broker_list_no`、`client_id`
- 支持 `key`、`http_port`、`http_enable`、`mqtt_enable`
- 运行时动态配置：`rpc.config_set(**ka)` 合并更新、写回 `/rpc.json`、立即热应用
- 未知 JSON 键忽略；非法 JSON 降级启动，不阻塞主流程
- 模块名：`import rpc`（唯一模块名）

完整模块 API 与示例见 [docs/MODULE.md](docs/MODULE.md)，配置键见 [docs/CONFIG.md](docs/CONFIG.md)，架构见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)，内存实测记录见 [docs/FIRMWARE_MEMORY_REPORT.md](docs/FIRMWARE_MEMORY_REPORT.md)，应用代码见 [apps/esp32c3_midea/README.md](apps/esp32c3_midea/README.md)。

## 一键构建

要求 Linux（或 WSL），脚本会自动检查/安装 apt 依赖、克隆 MicroPython v1.29.0 与 ESP-IDF v5.5.2、安装 esp32c3 工具链（已有 `~/.espressif` 会跳过）、复制源码、打补丁并编译。

```bash
python3 build.py
# 或
./build.sh

# 复用已有环境 / 指定 jobs
python3 build.py --mp-dir /root/mp --idf-dir /root/esp-idf --skip-install --jobs 16
python3 build.py --workdir ~/.cache/mpy_rpc_firmware --jobs 16
```

构建脚本会：

1. 复制 `src/mod_rpc.c`、`src/mod_rpc.h` 到 `ports/esp32/`
2. 复制 `src/rpc.py` 到 `ports/esp32/modules/`
3. 补丁 `ports/esp32/esp32_common.cmake`（加入 `mod_rpc.c`）
4. 补丁 `ports/esp32/main.c`（include `mod_rpc.h`，`soft_reset_exit` 调用 `rpc_deinit()`）
5. 更新 `boards/sdkconfig.base` 的 lwIP 配置（`MAX_SOCKETS=12`、`MAX_ACTIVE_TCP=16`、`TCP_SND_BUF/WND=2920`），必要时清理缓存重新生成 sdkconfig
6. 编译 mpy-cross 与 `ESP32_GENERIC_C3`
7. 输出到仓库根目录 `firmware.bin` 并打印大小/sha256

## 预编译固件与可复现性

- 仓库根目录 `firmware.bin` 是仓库内唯一固件 bin，便于直接下载
- 本次构建大小 1,715,168 字节，sha256 `69ffdeabb7a90847b9e618dd9bfcffc67479f0021f7ddea43bf3c407a24a38f5`
- `build.py` 已启用 `CONFIG_APP_REPRODUCIBLE_BUILD=y` 和固定 `SOURCE_DATE_EPOCH`（2026-01-01 UTC），但**不同机器/不同源码目录/不同工具链版本编译出的 bin 不保证字节完全一致**：
  - 实测同机不同源码目录构建，除 ESP-IDF app descriptor 的 ELF SHA256（32 字节）和镜像尾部 SHA256（32 字节）外，其余字节完全一致（功能一致）
  - 跨机器时编译器/ESP-IDF/MicroPython 版本、调试路径等都可能不同，请以 sha256 和功能测试为准

## 烧录

```bash
# 只更新应用（保留文件系统）
python -m esptool --port COM10 --baud 921600 write-flash 0x10000 firmware.bin
```

`boot.py` 示例（WiFi / BLE / webrepl 由设备自己的 `boot.py` 配置，不要提交到仓库）：

```python
import rpc
```

## `/rpc.json` 默认配置

首次 `import rpc` 且 `/rpc.json` 不存在时自动创建：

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

> 安全提示：默认模板使用公共 1883 broker，且固件当前未实现 ECDSA 验签；生产环境请修改 `broker_list` / `request_topic` / `key`，或改用自有 broker。

## 动态配置（即时生效并保存）

```python
# HTTP
r = rpc.config_set(add_broker='192.168.1.20:1883')
r = rpc.config_set(key='k9', http_port=8080, mqtt_enable=False)
r = rpc.config_set(broker_list=['192.168.1.20:1883', 'broker.emqx.io:1883'])
r = rpc.config_set(del_broker='test.mosquitto.org:1883')
r = rpc.config_set(request_topic='my/dev', mqtt_reply_topic='my/reply')
print(rpc.config_get())
```

```python
# MQTT RPC（client_mqtt）
client_mqtt.rpc(
    "r=rpc.config_set(add_broker='192.168.1.20:1883')",
    t='ESP32C3_XXXXXXXXXXXX', o=6, k=0, mb=6)
```

`config_set` 语义与 `multi_mqtt/rpc_config.py` 对齐：`broker_list` 完整替换；`broker_list_add`/`add_broker` 追加；`broker_list_del`/`del_broker` 删除；添加 broker 时未变化的 broker 连接保留；修改 `request_topic`/`client_id` 时 broker 重连。

## HTTP / WebSocket / MQTT 协议

- HTTP 静态文件：`/` → `/index.html`（从文件系统读取），分块发送
- HTTP RPC：`/<key><code>` 或 `/<key>/<code>`，默认 key=`-` → `/-<code>`；支持 `HEAD`、`OPTIONS`、CORS
- WebSocket：`GET /ws` 握手；默认文本/二进制回声；设置 `rpc.ws_handler` 后交给同步 handler
- MQTT：明文 1883，最多 5 个 broker（4 个实测稳定；5 个优化后连续 10 次 RPC 压测稳定；8 个暂未启用）
- MQTT 入站支持 QoS0/QoS1（PUBACK）；`req_id` 去除 `|sig` 后缀并做 16 条 / 150s 去重
- 回包字段：`req_id`、`r`、`stdout`、`ok`、`error`、`server_time`（设备 RTC Unix ms）、`server_from`（收到请求的 broker host）
- 回包广播到所有 READY broker；常见小回包合并为单次 send + 250ms 超时，避免多 broker 发送卡住网络任务
- 代码异常返回 `ok:false, error:"..."`（例如 `ImportError(...)`、`ZeroDivisionError(...)`），不会导致 RPC 超时

## 资源占用（实测，ESP32-C3，feature_midea + BLE + WiFi + webrepl + rpc）

| 场景 | GC free | IDF free | 总空闲 | 结果 |
|---|---:|---:|---:|---|
| 4 个 broker（本地测试） | 29,552 | 21,364 | ~50.9KB | 连续 10 次 RPC 广播正常 |
| 5 个 broker（本地测试，优化后） | 28,352 | 20,960 | ~49.3KB | 单次/连续 10 次 RPC 正常 |
| 5 个 broker 压测后 | 25,888 | 19,160 | ~45.0KB | 5 个仍 READY，HTTP 正常 |

- 网络任务栈：`RPC_NET_STACK_WORDS=3584`（ESP-IDF 栈单位是**字节**），压测后 high-water 约剩 1.9KB
- 静态配置缓冲：最多 5 个 broker；`RPC_HOST_LEN=48`；`RPC_SCRATCH_SIZE=1024`
- 8 个 broker 实测会因 IDF 堆/lwIP 缓冲不足出现网络任务阻塞 15~40 秒、broker 掉线重连；需要进一步降低 lwIP 缓冲/静态内存或改变回包策略后再启用

## 应用：美的空调 BLE（apps/esp32c3_midea）

原 `esp32c3_midea` 项目已合并到 `apps/esp32c3_midea/`，与固件内置 `rpc` 配合使用：

- `apps/esp32c3_midea/device/`：设备端源码（`feature_midea.py`、`blescan.py`、`midea_diag.py`）
- `apps/esp32c3_midea/prebuilt/`：可选预编译 `.mpy`（`feature_midea.mpy`、`midea_diag.mpy`）
- `apps/esp32c3_midea/web/`：网页控制台 `midea.html`（部署时复制为设备 `/index.html`）
- `apps/esp32c3_midea/legacy/`：旧独立 HTTP RPC 实现（`mdot.py`、`main.py`、`http_rpc.py`），仅作参考；使用本固件时由 `rpc` 取代

详见 [apps/esp32c3_midea/README.md](apps/esp32c3_midea/README.md)。

## 目录结构

```
build.py / build.sh       # 一键构建
firmware.bin              # 仓库内唯一预编译固件（根目录）
src/mod_rpc.c / .h       # C 模块 _rpc：网络任务、HTTP/WS/MQTT、job 调度
src/rpc.py                # 冻结模块 rpc：rpc.json、config_set、Python API
docs/MODULE.md            # rpc 模块完整文档与示例
docs/CONFIG.md            # rpc.json 配置参考
docs/ARCHITECTURE.md      # 架构、内存、并发模型
docs/FIRMWARE_MEMORY_REPORT.md  # 内存实测记录
apps/esp32c3_midea/       # 美的空调 BLE 应用（设备代码 / 网页 / 兼容旧版）
```
