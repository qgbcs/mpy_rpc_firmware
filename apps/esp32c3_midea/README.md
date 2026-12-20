# esp32c3_midea — 美的空调 BLE 控制应用

本目录是从本地 `esp32c3_midea` 项目合并进来的设备端应用代码，配合仓库根目录的
`firmware.bin`（内置 `rpc` 模块：HTTP/WS/MQTT RPC）使用。

## 目录结构

```
apps/esp32c3_midea/
├── device/                     # 设备端源码（复制到设备文件系统根目录）
│   ├── feature_midea.py        # 美的空调 BLE 直连协议、握手、RPC 函数
│   ├── blescan.py              # BLE 扫描诊断脚本
│   └── midea_diag.py           # WiFi/BLE/IDF 堆诊断脚本
├── prebuilt/                   # 可选预编译字节码（节省设备 RAM）
│   ├── feature_midea.mpy
│   └── midea_diag.mpy
├── web/
│   └── midea.html              # 网页控制台（部署时复制为设备 /index.html）
└── legacy/                     # 旧独立 HTTP RPC 实现，仅作参考
    ├── mdot.py
    ├── mdot.mpy
    ├── main.py                 # 旧 microdot 版本
    └── http_rpc.py             # 旧极简 asyncio HTTP RPC
```

## 与固件的配合方式

固件已经内置 `rpc` 模块（HTTP/WS/MQTT RPC），因此**不再需要** `legacy/` 里的
`mdot.py`、`main.py`、`http_rpc.py`，也不要再把旧 `mdot.mpy` 放到设备上。

设备文件系统建议布局：

```
/boot.py              # 用户自己维护，包含 WiFi 配置，不要提交到仓库
/rpc.json             # 首次 import rpc 自动创建
/feature_midea.py     # 或 feature_midea.mpy（二选一，.mpy 更省 RAM）
/index.html           # 由 web/midea.html 复制/重命名
```

`boot.py` 参考顺序（BLE 必须先于 WiFi 初始化）：

```python
import bluetooth
import feature_midea

# 1. 先初始化 BLE 控制器和 feature_midea 引擎
bluetooth.BLE().active(True)
feature_midea.prepare_ble()

# 2. 再连接 WiFi（凭据放设备本地 wifi.json 或 boot.py，不要提交）
# 3. 最后启动内置 rpc（HTTP/WS/MQTT）
import rpc
```

## 调用示例

HTTP：

```text
GET /-midea.state()
GET /-midea.scan(8)
GET /-midea.power(1)
GET /-midea.temperature(26.5)
```

MQTT RPC（经固件内置 `rpc`）：

```python
client_mqtt.rpc("r=midea.state()", t='ESP32C3_XXXXXXXXXXXX', o=6, k=0, mb=6)
```

网页控制台：把 `web/midea.html` 复制到设备 `/index.html`，浏览器访问
`http://<设备IP>/`；页面顶部可填写设备地址（默认占位 `http://192.168.1.100`）。

## 编译 `.mpy`（可选）

`prebuilt/` 中的 `.mpy` 由对应 `.py` 编译而来，用于降低设备导入时的 RAM 占用。
如需重新生成，可用 MicroPython 的 `mpy-cross`：

```bash
mpy-cross -march=rv32imc -o prebuilt/feature_midea.mpy device/feature_midea.py
mpy-cross -march=rv32imc -o prebuilt/midea_diag.mpy device/midea_diag.py
```

部署时只复制 `.py` 或 `.mpy` 其中一份到设备根目录，避免同名模块冲突。

## 注意

- `feature_midea.py` 是纯同步实现，不依赖 asyncio；BLE 回调只入队，主线程
  `Engine.pump()` 负责处理。
- 不要将真实 WiFi 密码、设备 topic、token 写入仓库；`boot.py` / `wifi.json` 只保留在设备本地。
- 固件 broker 上限为 5（4 个实测稳定，5 个优化后稳定；8 个暂未启用），详见根目录 `README.md`。
