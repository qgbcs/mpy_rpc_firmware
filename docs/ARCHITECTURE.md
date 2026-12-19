# 设计架构

## 1. 目标与约束

- 在 ESP32-C3 / MicroPython v1.29.0 上固化 HTTP 静态文件、WebSocket、`/-<代码>` HTTP RPC、MQTT RPC。
- 网络服务属于边缘/附加功能：**任何异常只能降级，不能阻塞 MQTT/HTTP RPC 主流程或设备启动**。
- MicroPython 单线程语义与 BLE 安全：网络 I/O 不在 MicroPython 主任务里直接调用 Python API。
- 内存受限：避免 Python asyncio/流对象占用 GC 堆；C 静态缓冲控制在 ~12KB，网络任务栈 4KB。

## 2. 总体结构

```
┌─────────────────────────────────────────────────────────────┐
│ MicroPython 主任务（GIL / GC / BLE / feature_midea）         │
│                                                             │
│  boot.py → import mdot                                      │
│     │  (frozen shim ports/esp32/modules/mdot.py)            │
│     ├─ 读取/创建 /rpc.json                                   │
│     ├─ http_config(port, enable, key)                       │
│     ├─ _run() / mqtt_start(...)                             │
│     └─ ws_handler / mdot API                                │
│                                                             │
│  mp_sched_schedule_node() 回调（mdot_job_cb）                │
│     ├─ rpc_exec()：exec 代码，取 r，非 str → repr            │
│     ├─ VFS：mp_vfs_stat/open/seek/read 静态文件分块          │
│     └─ ws_handler 调用                                       │
└──────────────▲──────────────────────────────────────────────┘
               │ job 调度 / 结果回传（仅通过 scheduler node）
┌──────────────┴──────────────────────────────────────────────┐
│ FreeRTOS 网络任务 mdot_net（栈 4096 字节）                   │
│                                                             │
│  select() 10ms 轮询                                         │
│   ├─ HTTP listener / 单活跃 HTTP 连接（共享 2KB 请求缓冲）   │
│   │    ├─ /token、/ws、/<key><code>、静态文件分块            │
│   ├─ WebSocket 状态机（最多 2 连接，1KB 帧缓冲）             │
│   └─ MQTT 客户端状态机（最多 3 明文 broker）                 │
│        ├─ CONNECT / SUBSCRIBE / PINGREQ / 重连退避           │
│        ├─ PUBLISH 解析（QoS0/1，PUBACK）                     │
│        ├─ req_id 去重（16 条 / 150s）                        │
│        └─ 回包广播到全部 READY broker                        │
└─────────────────────────────────────────────────────────────┘
```

### 为什么 C 模块 + 冻结 shim

- 旧 `mdot.py` 使用 asyncio + StreamReader/Writer，运行时 Python 堆开销大；在 BLE + WiFi + `feature_midea` 场景下容易触发 GC split heap 扩容，进一步挤占 IDF heap。
- 新实现把 socket、HTTP/WS/MQTT 状态机、静态缓冲全部放进 C（`_mdot`），网络任务不创建 Python 对象。
- `ports/esp32/modules/mdot.py` 是冻结 shim，只负责读取 `/rpc.json`、调用 C 配置接口、暴露 Python API 和 `ws_handler` 属性；`import mdot` 自动启动，保持旧用法兼容。

## 3. 任务与并发模型

### 网络任务（FreeRTOS）

- `xTaskCreate(mdot_net_task, "mdot_net", 4096, NULL, 1, &g_net_task)`
- **注意**：ESP-IDF 中 `xTaskCreate` 的栈深度单位是**字节**（`portSTACK_TYPE=uint8_t`），4096 即 4KB；`uxTaskGetStackHighWaterMark()` 返回值也是字节。
- 任务内只使用 lwIP socket API（`socket/connect/select/send/recv/close`），绝不直接调用 MicroPython API。
- 所有 socket 非阻塞 + `select()` 10ms 超时；HTTP 一次只服务一个活跃连接，WS 最多 2 个，MQTT 最多 3 个 broker。

### 主任务交互（scheduler node）

需要访问 MicroPython/VFS 的操作通过 `mp_sched_schedule_node()` 调度到主任务：

- `JOB_HTTP_RPC`：URL 解码后的代码在 mdot 模块 globals 中 exec，取 `r`，非 `str` 用 `repr`
- `JOB_MQTT_RPC`：解析请求 JSON → 去重 → exec → 构造回包 JSON
- `JOB_FILE_READ`：主任务内 `mp_vfs_stat/open/seek/read` 读取最多 2048 字节文件块
- `JOB_WS_DATA`：查找 globals 中的 `ws_handler`，有则调用，否则网络任务回退 echo

Job 结构（2 个槽位，共享内存池）：

```c
typedef struct {
    mp_sched_node_t sched;   /* 调度节点 */
    volatile uint8_t state;  /* FREE/WAIT/RUN/DONE */
    uint8_t kind;            /* HTTP_RPC / MQTT_RPC / FILE_READ / WS_DATA */
    uint8_t ok, dup, head_only, opcode;
    int8_t conn, broker;
    uint32_t offset, file_size;
    size_t data_len;
    char aux[160];           /* MQTT reply_topic / 文件路径 / 小字符串 */
    char data[2048];         /* 代码 / 请求 / 回包 / 文件块 / WS 数据 */
} mdot_job_t;
```

主任务在 REPL 等待输入（`mp_hal_stdin_rx_chr` 的 `MICROPY_EVENT_POLL_HOOK`）或阻塞点会自动执行 pending scheduler node，因此无需额外 Python 线程。

### 异常隔离

- `rpc_exec()` 使用 `nlr_push/nlr_pop` 捕获 Python 异常，返回 `ok=0` + `error`（repr），不会冒泡破坏网络任务。
- HTTP/WS/MQTT 的解析错误只关闭当前连接或丢弃当前包；配置错误只降级对应功能。
- `mdot_deinit()` 在 soft reset 时置停止标志、等待任务退出并清理 socket/任务；若任务未响应则强制删除。

## 4. 配置加载流程

```
import mdot
  └─ _apply_config()
       ├─ _load_config()
       │    ├─ 读 /rpc.json；不存在则写默认模板（含 machine_id topic）
       │    └─ JSON 非法 → 打印错误，返回安全默认（HTTP 80/- 开，MQTT 关）
       ├─ _resolve_config(cfg, machine_id)
       │    ├─ topic: request_topic_map[机器ID] > topic > request_topic > 机器ID
       │    ├─ reply_topic / brokers / broker_list_del / broker_list_no
       │    ├─ http_port / http_enable / key
       │    └─ mqtt_enable / client_id
       ├─ http_config(port, enable, key)
       ├─ http_enable → _run()（启动网络任务）
       └─ mqtt_enable && brokers → mqtt_start(...)；否则 mqtt_stop()
```

- `http_config` 只更新 C 侧配置；网络任务在循环顶部检查 `g_http_enabled` 与 `g_http_bound_port != g_port`，自动关闭旧 listener 并重新绑定（失败每 1 秒重试，不会忙等）。
- 若 `http_enable` 与 `mqtt_enable` 均为 false，shim 不调用 `_run()`，完全不启动网络任务。
- `mdot.reload()` 重复上述流程，实现配置热应用。

## 5. HTTP / WebSocket

### HTTP

- 请求缓冲 `g_http_buf[2048]`；一次仅一个活跃 HTTP 连接（`g_http_conn`），降低并发内存。
- 请求行拆分前先保存 headers 起始指针，`find_header()` 大小写不敏感查找 `Sec-WebSocket-Key`。
- 路由顺序：
  1. `OPTIONS` → 204 + CORS
  2. `/token` → `{"token": ""}`
  3. `/ws` → 101 Switching Protocols（mbedtls SHA1 + base64）
  4. 匹配 `/<key>` 前缀 → URL decode 后分配 `JOB_HTTP_RPC`；空代码 → `r=stat()`
  5. 其他 → 静态文件（`/` → `/index.html`，拒绝 `..`），按 2048 字节分块读取并发送
- 响应统一带 CORS、`Cache-Control: no-store`、`Connection: close`。

### WebSocket

- 最多 2 个 WS 连接，共享 `g_ws_buf[1024]`。
- 状态机：基础头 → 扩展长度 126 → mask → payload；支持分片/续帧的简化处理、ping→pong、close、文本/二进制。
- 单帧 >1024 字节回 close 1009。
- 数据通过 `JOB_WS_DATA` 交给主任务：存在 `ws_handler` 则调用（同步，参数 `bytes`），否则网络任务直接 echo。
- `ws_send_all()` 可被 handler 或其他代码调用，向所有 WS 连接发送（带互斥锁保护）。

## 6. MQTT RPC

### Broker 状态机

每个 broker：`DOWN → CONNECTING → WAIT_CONNACK → WAIT_SUBACK → READY`，失败进入退避重连（1s 起倍增到 30s）。

- CONNECT：MQTT 3.1.1，clean session，keepalive 60，无认证
- SUBSCRIBE：QoS0，packet id 1
- READY：30s 发 PINGREQ；10s 无 PINGRESP 或 90s 无任何收包则重连
- 共享 `g_mq_io[512]` 收包缓冲、`g_mq_tx[256]` 发包缓冲；流式解析支持跨 recv 分包

### PUBLISH 解析

- 固定头、remaining length（varint）、topic length/topic、QoS1 packet id、payload
- 计算 payload 长度时必须扣除 topic length 字段自身 2 字节与 QoS1 packet id 2 字节
- payload 长度超过 job 缓冲则丢弃；QoS1 始终回 PUBACK
- 解析完成后分配 `JOB_MQTT_RPC`，把请求交给主任务

### 主任务处理与回包

1. `json.loads` 请求 → 取 `req_id`、`reply_topic`、`code`
2. `req_id` 剥离 `|` 后签名部分，得到 base
3. 去重表（16 条，TTL 150s）：命中则标记 `dup=1`，不执行、不回包
4. 拷贝代码到 `g_scratch[2048]`，`rpc_exec()` 执行
5. 构造响应 JSON（手动拼接，64 位整数用自实现十进制转换，避免 newlib nano `%llu` 问题）：

```json
{
  "req_id": "<base>",
  "r": "<str>",
  "stdout": "",
  "ok": true,
  "error": "",
  "server_time": 1234567890123,
  "server_from": "broker.emqx.io"
}
```

6. 网络任务 `handle_done_jobs()` 将响应广播到所有 READY broker（`server_from` 记录收到请求的 broker）

### 时间

`server_time = (time.time() + 946684800) * 1000 + (uptime_ms % 1000)`。MicroPython `time.time()` 是 2000 纪元秒；设备未 NTP 时等价于 2000-01-01 + 运行时长，但格式始终为 Unix 毫秒。

## 7. 内存布局

### 静态缓冲区（约 12.2KB `.bss`）

| 缓冲区 | 大小 | 用途 |
|---|---:|---|
| `g_jobs[2]` | ~4.5KB | 每个 job：`data[2048] + aux[160]` + 状态 |
| `g_scratch` | 2048 | MQTT 代码/结果执行缓冲 |
| `g_http_buf` | 2048 | HTTP 请求共享缓冲 |
| `g_ws_buf` | 1024 | WS 帧共享缓冲 |
| `g_dedup` | 640 | 16×32 字节 req_id + 时间戳 |
| `g_cfg` + `g_cfg_stage` | 2×~552 | MQTT 配置与主任务→网络任务暂存 |
| `g_mq_io` | 512 | MQTT 收包 |
| `g_mq_tx` | 256 | MQTT 发包（CONNECT/SUBSCRIBE/PING/PUBACK） |
| `g_brokers` / `g_conns` / 其他 | ~500 | 连接与统计 |

### 任务栈

- 网络任务 4096 字节（实测 HTTP/WS/MQTT 压测后剩余约 2.1KB）。
- 之前使用 2048 字节时，lwIP 同步 socket 调用路径（`send`/`recv`/DNS）会把栈压到接近溢出，因此固定为 4KB。

### GC 堆行为

MicroPython ESP32 使用 GC split heap 自动扩容：初始 64KB，按需从 IDF heap 追加。可用 IDF heap 变小时，追加的 heap 区也会变小。因此 C 静态缓冲与任务栈会间接影响 GC 总容量；保持静态缓冲精简和 4KB 栈可让运行 `feature_midea` + 3 个 MQTT broker 后仍剩约 48–50KB 总空闲（GC free + IDF free）。

## 8. 固件集成补丁

`build.py` 对 MicroPython v1.29.0 做三处改动：

1. 复制 `src/mod_mdot.c`、`src/mod_mdot.h` 到 `ports/esp32/`，`src/mdot.py` 到 `ports/esp32/modules/`
2. `ports/esp32/esp32_common.cmake`：在 `list(APPEND MICROPY_SOURCE_PORT ...)` 中加入 `mod_mdot.c`
3. `ports/esp32/main.c`：
   - `#include "mod_mdot.h"`
   - `soft_reset_exit:` 后调用 `mdot_deinit();`

模块导出：

- `_mdot`：`run/stop/stat/reset_stat/ws_send_all/mqtt_start/mqtt_stop/http_config/_bind_globals`
- 冻结 `mdot`：读取 `/rpc.json`、自动启动、Python API、`ws_handler`

## 9. 构建流水线

`build.py`：

1. 检查系统依赖（git/make/gcc/cmake/ninja/python3；缺失且 root+apt 时自动安装）
2. `git clone --branch v1.29.0 --depth 1` 克隆 MicroPython
3. `git clone --branch v5.5.2 --depth 1 --recursive --shallow-submodules` 克隆 ESP-IDF
4. 若 `~/.espressif` 无工具链则执行 `./install.sh esp32c3`
5. 复制源码 + 幂等打补丁
6. bash 中设置 `IDF_PATH`、`IDF_PATH_FORCE=1`，`source export.sh`，依次执行：
   - `make -C ports/esp32 BOARD=ESP32_GENERIC_C3 submodules`
   - `make -C mpy-cross -jN`
   - `make -C ports/esp32 BOARD=ESP32_GENERIC_C3 -jN`
7. 复制 `micropython.bin` 到 `prebuilt/ESP32_GENERIC_C3_mdot_v1.29.0.bin` 并输出大小与 sha256

## 10. 降级与限制

- 未实现 ECDSA 验签：`req_id` 只剥离 `|sig` 并去重；公共 broker 上存在被任意投递代码的风险。
- 明文 1883、最多 3 个 broker，不支持 TLS/认证。
- `server_time` 依赖设备 RTC，未做 NTP。
- `ws_handler` 同步；旧 async handler 需改写。
- 不支持 HTTP Basic Auth、URL 别名、`pub_key` 验签等 `server_http.py` 高级能力。
- 仅验证 ESP32-C3 / v1.29.0 / IDF 5.5.2；其他芯片/版本需调整 `build.py` 中 `BOARD` 与板级配置。
