# AGENTS.md — mpy_rpc_firmware 协作与发布流程

本文件给后续 AI/开发者提供最短、最安全的修改、构建、刷写与验证流程。

## 铁律

- **不要把真实 topic、密钥、WiFi 密码、GitHub token 写进仓库或提交历史。** 设备端的
  `/rpc.json`、`/wifi.json`、`boot.py` 属于设备私有文件，不要复制进仓库。
- **边缘功能绝不阻塞主流程**：HTTP/WS/MQTT RPC 是主流程；配置读取失败、MQTT broker
  不可用等情况只能降级，不能导致设备无法启动或 HTTP/RPC 完全不可用。
- 只做与当前任务相关的修改；不要把临时测试文件、`__pycache__`、构建中间产物提交。
- 提交前确认 `git status` 干净，`firmware.bin` 必须由当前源码重新构建验证过。

## 仓库结构

- `src/mod_rpc.c`、`src/mod_rpc.h`：C 模块 `_rpc`，负责 HTTP/WS/MQTT 网络任务与
  `mp_sched_schedule_node` 回到 MicroPython 主任务执行。
- `src/rpc.py`：冻结进固件的 `rpc` 模块 shim，负责 `/rpc.json`、配置管理、HTTP/WS/MQTT 启动。
- `build.py` / `build.sh`：复制源码到 MicroPython 源码树、打补丁、配置 lwIP、编译并输出根目录 `firmware.bin`。
- `docs/`：模块 API、配置、架构与内存实测记录。
- `apps/esp32c3_midea/`：设备端示例应用与网页；不要将其中的真实设备配置提交。
- `firmware.bin`：仓库内唯一预编译固件，应随源码更新一起提交。

## 构建流程（概括）

在 Linux/WSL 中执行（当前构建机复用已有源码树即可增量构建）：

```bash
cd /root/mpy_rpc_firmware
python3 build.py \
  --workdir /root/mpy_rpc_firmware/.work \
  --mp-dir /root/mp \
  --idf-dir /root/esp-idf \
  --skip-install --jobs 16
```

`build.py` 会执行：

1. 复制 `src/mod_rpc.c`、`src/mod_rpc.h` 到 `ports/esp32/`，复制 `src/rpc.py` 到
   `ports/esp32/modules/rpc.py`；
2. 补丁 `esp32_common.cmake`、`main.c`、`boards/sdkconfig.base`（已补丁则跳过）；
3. 编译 `mpy-cross` 与 `ports/esp32 BOARD=ESP32_GENERIC_C3`；
4. 输出 `firmware.bin` 到仓库根目录并打印大小/SHA256。

只改 C 源码或 `rpc.py` 都需要重新 freeze 并链接固件；增量构建可用上述复用参数。

## 刷写流程（保留设备文件系统）

`firmware.bin` 是 application image，写入 `0x10000` 即可；**不要 `erase-flash`，不要重刷
bootloader/partition table**，否则会清空设备文件系统（`boot.py`、`rpc.json`、`feature_midea.mpy`、
`M.mpy`、`index.html`、`wifi.json` 等）。

```bash
# 示例：根据实际串口替换 COMx / /dev/ttyUSBx
C:\QGB\miniforge3\python.exe -m esptool --chip esp32c3 --port COM10 --baud 921600 \
  --before default_reset --after hard_reset \
  write-flash 0x10000 firmware.bin
```

多台设备逐台刷写，刷前可用 `read-mac` 确认设备身份；刷后必须看到
`Hash of data verified.`。

## `rpc.py` 热更新（仅调试/快速验证，不替代正式固件）

MicroPython 的 `sys.path` 顺序为 `['', '.frozen', '/lib']`：顶层 `import rpc` 会先搜索
文件系统（根目录 `/rpc.py` 或 `/rpc.mpy`），再搜索冻结模块 `.frozen`。因此**只修改
`src/rpc.py` 且不改 `_rpc` C 接口时，可以不重编译固件，临时上传文件系统覆盖运行**。

推荐步骤：

1. 先确认本次改动只涉及 `rpc.py`，且没有改 `src/mod_rpc.c`、`mod_rpc.h`、构建配置或 C 导出的 `_rpc` API。
2. 用与固件同版本的 `mpy-cross` 编译字节码（推荐，避免启动时编译 `.py` 增加 RAM/耗时）：

   ```bash
   /root/mp/mpy-cross/build/mpy-cross -o /tmp/rpc.mpy src/rpc.py
   ```

3. 上传到设备根目录 `/rpc.mpy`（或直接传 `/rpc.py`）。先删除设备上已有的旧
   `/rpc.py` 和 `/rpc.mpy`，避免 `.py` 与 `.mpy`、或旧热更新文件互相遮挡。
4. 软复位或断电重启设备（`machine.reset()` / Ctrl-D / 重新上电），让 `boot.py` 的
   `import rpc` 从文件系统加载；验证 `/rpc.json` 配置、`rpc.config_get()`、HTTP/MQTT RPC
   及本次改动行为。
5. **正式发布前删除设备根目录的 `/rpc.py` 和 `/rpc.mpy`**：否则文件系统版本会永久
   遮蔽后续固件里的冻结 `rpc.py`，导致“刷了新固件但仍是旧 rpc 代码”。重新刷 app 分区
   不会自动清理这两个文件。

风险与限制：

- `rpc.py` 热更新文件若有语法错误、与当前 `_rpc` C 模块不兼容，`boot.py` 中 `import rpc`
  会失败，HTTP/MQTT 服务不会启动；需串口/REPL 删除坏文件或重刷。
- `.py` 在每次启动时编译，会增加启动时间和 GC 压力；`.mpy` 必须与固件 MicroPython
  版本匹配（当前 v1.29.0）。
- 热更新不会进入 git/固件产物，只适合调试和快速验证；长期方案仍是在 `src/rpc.py`
  修改后重新构建并刷写 `firmware.bin`（冻结模块更省 RAM、启动更快、可复现）。
- 不要用热更新改 C 层逻辑（缓冲区、任务栈、lwIP、socket 数量等）；这些必须重新编译固件。

## 验证清单

- 设备启动：串口日志出现 WiFi 连接、`STAGE_RPC` 与 `rpc.stat()`；`lfd >= 0`、`task=1`、
  `nbr` 与 `/rpc.json` 配置一致。
- 配置保留：`rpc.config_get()` 包含规范键与兼容键（`topic`、`reply_topic`、
  `broker_list`、`http_key`），且返回 list 为独立副本。
- 启动懒加载：新启动后 `rpc._ALIASES is None`；`_active_rc` 只保存 12 个规范键。
- 文件系统：刷写/热更新后确认 `boot.py`、`/rpc.json`、应用文件仍在。
- 修改 RPC 执行语义后，同时验证跨请求持久化（`import os; r=dir()` 后再 `r=dir()`）
  与顶层变量/函数可见性。
- 设备端探测避免一次发送超长或多语句路径导致解析失败；可用单表达式 HTTP RPC、
  串口 raw REPL 交叉验证，不要仅凭一次 HTTP 超时判断代码故障。
