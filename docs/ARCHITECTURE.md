# 架构设计

## 总览

```
boot.py → import rpc
            │
            ├─ 读取/创建 /rpc.json → rpc.config_set()/reload()
            ├─ 冻结 shim ports/esp32/modules/rpc.py
            │     └─ ws_handler / config_set / config_get / stat ...
            │
            └─ C 模块 _rpc (ports/esp32/mod_rpc.c)
                  ├─ FreeRTOS 网络任务 rpc_net（3584 字节栈）
                  │    ├─ HTTP 静态文件 + RPC + WebSocket
                  │    └─ MQTT 3.1.1 客户端状态机（最多 5 个明文 broker）
                  └─ mp_sched_schedule_node() 回调到 MicroPython 主任务
                       └─ 执行代码 / VFS 读取 / ws_handler / config_set
```

## 为什么用 C 网络任务

- 旧 asyncio 版 HTTP 服务使用 StreamReader/Writer，运行时 Python 堆开销大；在 BLE + WiFi + `feature_midea` 场景下容易触发 GC split heap 扩容，进一步挤占 IDF heap。
- 新实现把 socket、HTTP/WS/MQTT 状态机、静态缓冲全部放进 C（`_rpc`），网络任务不创建 Python 对象。
- `ports/esp32/modules/rpc.py` 是冻结 shim，只负责读取 `/rpc.json`、调用 C 配置接口、暴露 Python API 和 `ws_handler`；`import rpc` 自动启动。

## 任务与并发

- 网络任务：`xTaskCreate(rpc_net_task, "rpc_net", 3584, NULL, 1, &g_net_task)`
  - 注意 ESP-IDF `xTaskCreate` 栈深度单位是**字节**（`portSTACK_TYPE=uint8_t`），不是字；3584 字节压测后 high-water 约剩 1.9KB。
- 所有 socket 非阻塞 + `select()` 10ms 超时；HTTP 一次只服务一个活跃连接，WS 最多 2 个，MQTT 最多 5 个 broker。
- 网络任务绝不直接调用 MicroPython API。需要执行 Python 时创建 `rpc_job_t`，用 `mp_sched_schedule_node()` 回调主任务：
  - `JOB_HTTP_RPC`：URL 解码后的代码在 `rpc` 模块 globals 中 exec，取 `r`，非 `str` 用 `repr`
  - `JOB_MQTT_RPC`：解析 JSON 请求，执行代码，构造 JSON 回包
  - `JOB_FILE_READ`：分块读取静态文件
  - `JOB_WS_DATA`：调用 `ws_handler` 或默认 echo
  - `JOB_WS_SEND`：由主任务调用 `ws_send_all` 触发
- 异常处理：`nlr_push` 捕获异常，把异常对象 repr 写入结果；HTTP 返回错误文本，MQTT 返回 `{"ok":false,"error":"..."}`，不会导致超时或阻塞网络任务。

## 内存与缓冲

- `g_jobs[2]`：每个 job 含 2KB data 缓冲；`g_scratch[1024]` 用于 MQTT RPC code/result
- `g_http_buf[2048]`、`g_ws_buf[1024]`、`g_mq_io[512]`、`g_mq_tx[256]`
- `g_cfg` / `g_cfg_stage`：最多 5 个 broker，`RPC_HOST_LEN=48`
- `g_dedup[16]`：req_id 24 字节 + 时间戳，TTL 150 秒
- `g_brokers[5]`：host 48 + port + fd + 状态 + 定时字段

MicroPython ESP32 使用 GC split heap 自动扩容：初始 64KB，按需从 IDF heap 追加。可用 IDF heap 变小时，追加的 heap 区也会变小。因此 C 静态缓冲与任务栈会间接影响 GC 总容量。

## broker 数量与 lwIP 配置

`build.py` 会在 `boards/sdkconfig.base` 中设置：

```
CONFIG_LWIP_MAX_SOCKETS=12
CONFIG_LWIP_MAX_ACTIVE_TCP=16
CONFIG_LWIP_TCP_SND_BUF_DEFAULT=2920
CONFIG_LWIP_TCP_WND_DEFAULT=2920
```

原因：

- 默认 `MAX_SOCKETS=10`；5 个 broker 最坏需要 5 MQTT + 1 HTTP 监听 + 1 HTTP 连接 + 2 WS + 1 webrepl 监听 + 1 webrepl 连接 = 11 个 socket，必须提高
- 默认 `TCP_SND_BUF/WND=5760` 每连接最坏约 11.5KB；5 连接最坏 57KB，超过可用 IDF heap。降到 2920（满足 lwIP `2*MSS` sanity 检查）显著降低峰值
- `MAX_BROKERS=5`：4 个实测稳定；5 个在 10 次连续 RPC 广播压测下稳定；8 个实测会因 IDF 堆/lwIP 缓冲不足出现网络任务阻塞 15~40 秒、broker 掉线重连，暂未启用

MQTT 回包发送优化：

- 常见小回包（总长 ≤512）合并成一次 `send()`，超时 250ms；超过 512 回退分段发送
- 未变化的 broker 在 `config_set` 时保留现有连接；仅变化/新增的 broker 重连
- 这避免了之前多 broker 广播时多段 send 各自等待 1 秒超时、把网络任务卡住的问题

## 配置热更新

`rpc.config_set(**ka)`：

1. 别名归一化（`add_broker`→`broker_list_add` 等），未知键忽略
2. 读取现有 `/rpc.json`（保留未知键），按 rpc_config.py 语义合并
3. `_resolve_config(strict=True)` 校验（broker 数量 ≤5、端口、key、client_id 等）
4. 写临时文件 → rename 覆盖 `/rpc.json`
5. `_apply_config()`：`http_config(port, enabled, key)` + `mqtt_start/mqtt_stop`，C 网络任务在循环顶部应用
6. 失败时尝试回滚文件并重新应用

HTTP 端口/key 变更时，网络任务只关闭监听 socket，不关闭已接入的 HTTP 连接，保证当前 `config_set` 请求能收到回包。

## 启动流程

1. `boot.py` 连接 WiFi / BLE / webrepl（设备私有配置，不入库）
2. `import rpc`
3. shim 读取 `/rpc.json`；缺失则用 `machine_id()` 创建默认配置
4. `http_config()` 配置端口/开关/key，`run()` 启动网络任务
5. `mqtt_start()` 配置 broker/topic/client_id；网络任务连接 broker 并 SUBSCRIBE
6. 坏 JSON 时降级为 HTTP 默认配置、MQTT 关闭，打印 `[rpc] ...`，不阻塞启动

## 构建补丁

`build.py` 自动完成：

1. 复制 `src/mod_rpc.c`、`src/mod_rpc.h` 到 `ports/esp32/`，`src/rpc.py` 到 `ports/esp32/modules/`
2. `ports/esp32/esp32_common.cmake`：在 `list(APPEND MICROPY_SOURCE_PORT ...)` 中加入 `mod_rpc.c`
3. `ports/esp32/main.c`：
   - `#include "mod_rpc.h"`
   - `soft_reset_exit:` 后调用 `rpc_deinit();`
4. `boards/sdkconfig.base` 写入 lwIP 配置并清理缓存 sdkconfig
5. 编译 mpy-cross 与 `ports/esp32`，复制 bin 到仓库根目录 `firmware.bin`

## 已知限制

- 明文 1883，不支持 TLS/认证；未实现 ECDSA 验签
- 最多 5 个 broker；8 个暂未启用
- HTTP 单活跃连接，WS 最多 2 个
- `ws_handler` 为同步函数；旧 asyncio 版的 async handler 需适配
- 设备未 NTP 时 `server_time` 基于 2000 纪元 + 运行时长，不是真实 Unix 时间
