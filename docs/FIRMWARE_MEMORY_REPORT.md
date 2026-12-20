# ESP32-C3 MicroPython v1.29.0 固件内置 HTTP/WS/MQTT RPC — 内存实测记录

> 历史记录说明：第 1~5 节是早期 `mdot`（3 broker / 8KB 网络栈）阶段的实测数据，保留作内存对比基线；
> 最新 `rpc`（5 broker 上限、网络栈 3584 字节、`/rpc.json` + `config_set`）说明见第 6 节和仓库根目录 `README.md`。
> 当前唯一预编译固件位于仓库根目录 `firmware.bin`。

测试设备：ESP32-C3，COM10 @ 115200，WiFi 已连接（IP 示例 `192.168.1.100`）。
官方固件：ESP32_GENERIC_C3-20260824-v1.29.0.bin（MicroPython v1.29.0 / ESP-IDF v5.5.2）。
早期自定义固件：`ESP32_GENERIC_C3_mdot_v1.29.0.bin`
（application 1,707,056 字节，total 1,772,592；相对官方 app +17,856 字节；sha256 `776d61d9018f5ae100e3d8f01b2855840886c2da2b39bccd3124b60daf24c31c`）。

> 说明：`GC free` 为 `gc.mem_free()`；`IDF free` 为 `esp32.idf_heap_info(4)` 四个 heap 的 free 之和；
> “总剩余” = `GC free + IDF free`，是后续 WiFi/BLE/Python 分配真正还能用的粗略上限。
> 所有数字单位均为字节，括号内为 KiB。

## 1. 三组核心对比

| 场景 | GC free | IDF free | 总剩余 | 备注 |
|---|---:|---:|---:|---|
| 当前旧固件（`mdot.py` + asyncio + feature_midea + BLE/WiFi） | 37,744 ~ 39,136 | 39,448 | ~77,192 ~ 78,584（~76 KiB） | 旧固件实测基线；BLE 连接后曾只剩 3~8KB |
| 官方 bin，无任何 py 代码（仅默认空 `boot.py`） | 177,040 | 161,184 | 338,224（330.3 KiB） | VFS 512 块中 509 空闲 |
| 自定义固件，无任何 py 代码（clean） | 177,184 | 148,576 | 325,760（318.1 KiB） | 静态开销 12,464（~12.2 KiB） |
| 自定义固件 + BLE + WiFi + webrepl + `feature_midea.mpy` + 内置 mdot HTTP/WS（无 MQTT 配置） | 35,440 | 24,352 | 59,792（58.4 KiB） | boot 日志 `STAGE_MDOT` |
| 自定义固件 + 上述全部 + 3 个 MQTT broker 已 READY | 35,216 | 22,396 | 57,612（56.3 KiB） | `gc.collect()` 后稳态 |
| 上述全部 + HTTP 静态文件/RPC/WS/MQTT 压力测试后 | 31,632 | 20,920 | 52,552（51.3 KiB） | `gc.collect()` 后；IDF 最小空闲块 1,616 |

结论：运行 `feature_midea`（BLE 先行 + WiFi + webrepl）并开启内置 HTTP/WS/MQTT RPC 后，
**稳态仍剩约 56 KiB 总空闲**（GC 约 34~35KB + IDF 约 22KB）；压测后约 51KB。
自定义固件相对官方 clean 的固定 RAM 开销为 **约 12.2 KiB**（静态缓冲区 `.bss`），
网络任务栈 8KB 在启动网络任务时从 IDF heap 动态分配。

## 2. 分阶段启动内存（同一份 `boot.py` 顺序执行）

### 2.1 官方固件 + BLE/WiFi/webrepl/feature_midea（无 mdot）

| 阶段 | GC free | IDF free | 总剩余 |
|---|---:|---:|---:|
| STAGE0（import 后、BLE 前） | 176,192 | 157,024 | 333,216 |
| STAGE_BLE（`bluetooth.BLE().active(True)` 后） | 146,944 | 98,072 | 245,016 |
| STAGE_WIFI（WiFi + webrepl 后） | 93,392 | 39,772 | 133,164 |
| STAGE_MIDEA（`feature_midea.prepare_ble()` 后） | 51,248 | 39,772 | 91,020 |

原始 IDF 四元组：
- STAGE0: `[(6044,5664,5632,5664),(10576,10160,9216,10160),(116496,115624,114688,115624),(126272,25576,24576,25576)]`
- STAGE_BLE: `[(6044,5664,5632,5664),(10576,28,20,28),(116496,88752,86016,88752),(126272,3628,3584,4)]`
- STAGE_WIFI/MIDEA: `[(6044,5664,5632,5664),(10576,4,0,4),(116496,34100,32768,33644),(126272,4,0,4)]`

### 2.2 自定义固件 + BLE/WiFi/webrepl/feature_midea/mdot HTTP/WS（无 MQTT 配置）

| 阶段 | GC free | IDF free | 总剩余 |
|---|---:|---:|---:|
| STAGE0 | 176,112 | 144,416 | 320,528 |
| STAGE_BLE | 134,576 | 85,520 | 220,096 |
| STAGE_WIFI | 81,024 | 27,236 | 108,260 |
| STAGE_MIDEA | 38,912 | 27,256 | 66,168 |
| STAGE_MDOT（import mdot 后，HTTP/WS 已启动） | 35,440 | 24,352 | 59,792 |

原始 IDF 四元组：
- STAGE0: `[(6044,5664,5632,5664),(10576,10160,9216,10160),(113664,12968,12800,12968),(116496,115624,114688,115624)]`
- STAGE_BLE: `[(6044,5664,5632,5664),(10576,24,16,24),(113664,3628,3584,4),(116496,76204,73728,76204)]`
- STAGE_WIFI: `[(6044,5664,5632,5664),(10576,4,0,4),(113664,4,0,4),(116496,21564,20480,19612)]`
- STAGE_MIDEA: `[(6044,5664,5632,5664),(10576,4,0,4),(113664,4,0,4),(116496,21584,20480,19612)]`
- STAGE_MDOT: `[(6044,5664,5632,5664),(10576,4,0,4),(113664,4,0,4),(116496,18680,17408,18468)]`

### 2.3 自定义固件 clean（无 py 代码）

- `gc.mem_alloc() = 1,504`，`gc.mem_free() = 177,184`
- `idf_heap_info(4) = [(6044,5664,5632,5664),(10576,10160,9216,10160),(113664,17128,12800,13184),(116496,115624,114688,115624)]`
- IDF free = 148,576；总剩余 = 325,760
- VFS：512 块，509 空闲（`boot.py` 为空文件）

### 2.4 自定义固件 + 3 个 MQTT broker READY

- `gc.mem_alloc() = 45,168`，`gc.mem_free() = 35,216`（GC 堆约 80,384）
- `idf_heap_info(4) = [(6044,5664,5632,5664),(10576,4,0,4),(113664,4,0,4),(116496,16724,16384,2752)]`
- IDF free = 22,396；总剩余 = 57,612
- 网络任务栈：配置 2048 words（8KB），压测后 high-water 剩 588 words（2,352 字节），峰值使用约 5,840 字节。

## 3. 功能验证结果

全部在自定义固件 + BLE + WiFi + webrepl + feature_midea 同时运行的条件下通过：

- HTTP：`/token`、`/‑<代码>` RPC（如 `/-r=2%2B3` → `5`、`r=stat()`、异常 repr）、
  `/` 与 `/index.html`（14,590 字节，分块读取）、404、OPTIONS 204、HEAD、CORS 头。
- WebSocket：`/ws` 文本/二进制回声；设置 `mdot.ws_handler` 后由 handler 接管并可 `mdot.ws_send_all()` 推送；
  清空 handler 恢复回声。
- MQTT RPC：3 个明文 1883 broker 全部 READY；PC 侧分别订阅 3 个 broker，均收到同一份回包（广播）；
  回包 `req_id` 已剥离 `|sig`；`r`/`stdout`/`ok`/`server_time`/`server_from` 字段完整且为合法 JSON；
  相同 `req_id` 重复投递被去重（无第二次回包）；异常代码返回 `ok=false` 与 `error`；入站 QoS1 PUBLISH 可处理；
  启动时读取 `/mqtt.json` 自动连接（测试后已从设备删除该测试配置）。
- 主流程不被边缘功能阻塞：HTTP/WS/MQTT 压测（3×14.6KB 静态文件、5 次 RPC、10 次 WS、3 次 MQTT 请求）全部成功。

## 4. 实现要点与源码

源码位于仓库 `src/`（当前版本已改为 `rpc.py` + `mod_mdot.c`，旧 `mdot.py` 仅作兼容别名）：

- `mod_mdot.c`：C 模块 `_mdot`，独立 FreeRTOS 任务跑 HTTP/WS/MQTT 网络 I/O，不直接调用 MicroPython API；
  exec、VFS 文件读取、`ws_handler` 通过 `mp_sched_schedule_node()` 回到 MicroPython 主任务执行，保证 BLE/单线程语义安全。
- `mod_mdot.h`：`mdot_deinit()` 声明，soft reset 时清理任务/套接字。
- `rpc.py`：冻结模块 `rpc`，负责 `/rpc.json`、`config_set/config_get` 和 HTTP/WS/MQTT 启动；
  暴露 `run/stop/stat/reset_stat/ws_send_all/mqtt_start/ws_handler` 等。
- `mdot.py`：旧模块名兼容别名，内部转发到 `rpc`。

静态缓冲区（约 12.2KB `.bss`）：
- 2 个 job（每个 `data[2048] + aux[160]`）、`g_scratch[2048]`、`g_http_buf[2048]`、`g_ws_buf[1024]`、
  `g_mq_io[512]`、`g_mq_tx[256]`、dedup 环 16×32、配置 staging 等。
- 网络任务栈 2048 words（8KB）。

### 构建集成

1. 将 `mod_mdot.c`、`mod_mdot.h` 放到 `ports/esp32/`，`mdot.py` 放到 `ports/esp32/modules/`。
2. `ports/esp32/esp32_common.cmake` 的 `MICROPY_SOURCE_PORT` 加入 `mod_mdot.c`。
3. `ports/esp32/main.c` include `mod_mdot.h`，在 `soft_reset_exit:` 后调用 `mdot_deinit();`。
4. `export IDF_PATH=/root/esp-idf IDF_PATH_FORCE=1 && . /root/esp-idf/export.sh` 后
   `make -C ports/esp32 BOARD=ESP32_GENERIC_C3 -j16`。

### 烧写

```powershell
# 仅更新 app（保留官方 bootloader/分区表）：
python -m esptool --port COM10 --baud 921600 write-flash 0x10000 firmware.bin

# 彻底 clean（会清空 FAT 文件系统）：
# erase-flash 后先刷 bootloader 到 0x0、分区表到 0x8000，再刷 app 到 0x10000
```

## 5. 已知限制/备注

- 未实现 ECDSA 验签：按约定直接剥离 `req_id` 的 `|sig` 部分并做 req_id 去重（16 条 / 150s TTL）；
  公共 broker 上使用建议改用专用 topic 或后续补验签。
- `server_time` 按 MicroPython `time.time()`（2000 纪元）换算成 Unix 毫秒；设备未做 NTP 对时，
  当前值等于 2000-01-01 + 运行时长，不是真实 UTC 时间；如需真实时间可加 NTP 同步。
- `ws_handler` 为同步函数（`feature_midea` 为同步引擎）；旧 `mdot.py` 的 async handler 需要改为同步或包一层。
- 仅支持明文 1883 broker（当前上限 5 个），不支持 TLS/用户名密码。
- 未在真实空调 BLE 连接下做长时间压力测试（已完成 BLE 控制器激活 + `feature_midea.prepare_ble()`）；
  如需验证 BLE 连接后的极限内存，可接入第二台 C3 做对端压力测试。
- 旧固件全片备份保留在本机：
  `C:\Users\Administrator\AppData\Local\Temp\esp32work\flash_backup_current.bin`（含旧配置，未放入 git 工作区）。

## 6. 更新（2026-12-20）：`/rpc.json` 配置支持与独立仓库

固件已支持 `/rpc.json`（首次运行自动创建，兼容项目 `rpc.json` 的 HTTP/MQTT 相关键，未知键忽略）：

- 默认 topic 自动取机器 ID：`ESP32C3_<芯片 unique_id 大写十六进制>`
- 支持 `request_topic` / `topic` / `request_topic_map`、`mqtt_reply_topic`、`broker_list_add` / `broker_list` / `brokers` / `broker_list_del` / `broker_list_no`、`client_id`
- 支持 `http_enable`、`http_port`、`key`（HTTP RPC URL 前缀）、`mqtt_enable`
- 非法 JSON 降级为 HTTP 默认配置且关闭 MQTT；`rpc.reload()` 可热应用

完整代码、一键构建脚本与文档已提交到：
https://github.com/qgbcs/mpy_rpc_firmware

- 最新固件（rpc 模块版）：仓库根目录 `firmware.bin`（仓库内唯一固件 bin）
  （1,715,440 字节，sha256 `2def1650d696d09282efcb0559d86725cc7e26728e80adaa03a605247a8bb414`）
- 模块改名 `rpc`（`import rpc`，旧 `import mdot` 兼容），新增 `rpc.config_set(**ka)` 运行时动态配置并写回 `/rpc.json`
- broker 上限 5：实测 4 稳定、5 优化后连续 10 次 RPC 压测稳定；8 仍因内存/lwIP 缓冲不足未启用
- lwIP 配置：MAX_SOCKETS=12、MAX_ACTIVE_TCP=16、TCP_SND_BUF/WND=2920；网络任务栈 3584 字节（ESP-IDF `xTaskCreate` 栈深度单位是字节）
- 资源占用最新实测见仓库根目录 `README.md` 的“资源占用”表：4/5 broker 连续 RPC 后仍剩约 45~51KB 总空闲，高于旧固件 BLE 连接后的 3~8KB。
