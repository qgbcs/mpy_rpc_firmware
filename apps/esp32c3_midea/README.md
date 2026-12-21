# esp32c3_midea — 美的空调 BLE 控制应用

本目录是从本地 `esp32c3_midea` 项目合并进来的设备端应用代码，配合仓库根目录的
`firmware.bin`（内置 `rpc` 模块：HTTP/WS/MQTT RPC）使用。

## 目录结构

```
apps/esp32c3_midea/
├── device/                     # 设备端源码（复制到设备文件系统根目录）
│   ├── feature_midea.py        # 美的空调 BLE 直连协议、握手、RPC 函数
│   ├── ble_rpc.py              # BLE 互联 RPC：设备间通过蓝牙执行任意代码
│   ├── blescan.py              # BLE 扫描诊断脚本
│   └── midea_diag.py           # WiFi/BLE/IDF 堆诊断脚本
├── prebuilt/                   # 可选预编译字节码（节省设备 RAM）
│   ├── feature_midea.mpy
│   ├── ble_rpc.mpy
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

`boot.py` 参考顺序（BLE 控制器必须先于 WiFi 初始化；`feature_midea` 默认懒加载）：

```python
import bluetooth

# 1. 先激活 BLE 控制器（否则 WiFi 启动后再初始化 BLE 会触发 emi.c 164 assert）
bluetooth.BLE().active(True)

# 2. 再连接 WiFi（凭据放设备本地 wifi.json 或 boot.py，不要提交）
# 3. 最后启动内置 rpc（HTTP/WS/MQTT）
import rpc
# 注意：boot.py 不导入 feature_midea，开机不加载空调模块
```

`feature_midea` 只在 `midea.html` 首次发起 RPC 时按需加载并调用 `prepare_ble()`：
`midea.html` 会先执行一次 `import feature_midea; midea=feature_midea; r=midea.prepare_ble()`，
之后 `midea.state()` / `midea.scan()` / `midea.connect()` 等调用均可用。
如果不用网页而直接通过 HTTP/MQTT RPC 调用，需要先手动执行一次上述加载代码。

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

## BLE RPC 互联（`ble_rpc`）

`ble_rpc` 让两台 ESP32-C3 通过 BLE 互相发送 RPC 代码并取回结果，不依赖 WiFi/MQTT。
服务端在固件 `rpc` 模块的 globals 中执行代码（与 HTTP/MQTT RPC 同一命名空间），
结果取变量 `r`，返回 JSON；协议为 GATT service `0xFFF0` / RX `0xFFF1` write /
TX `0xFFF2` notify，长度前缀分片，自动协商 MTU。

设备端部署 `ble_rpc.py` 或 `ble_rpc.mpy` 到根目录后：

```python
import ble_rpc as br

# 被调用方：广播并提供 BLE RPC 服务（默认名称 BRPC-<机器ID后4位>）
br.serve()

# 调用方：扫描/连接/执行任意代码
items = br.scan(3)              # [{'addr': '..', 'name': 'BRPC-87B4', 'rssi': ..}, ...]
br.connect('BRPC-87B4')         # 也可传 scan 结果或 MAC
print(br.rpc('r=1+1'))          # {'ok': True, 'r': '2'}
print(br.rpc("import os; r=os.listdir('/')"))
print(br.rpc('r=1/0'))          # {'ok': False, 'error': "ZeroDivisionError(...)"}
br.disconnect()

# 一步完成（扫描+连接+调用+断开）
print(br.call('BRPC-87B4', 'r=6*7'))

# 状态/停止
print(br.status())
br.stop()
```

注意：

- 两端 `boot.py` 仍需先激活 BLE 控制器再初始化 WiFi（见上文）。
- `ble_rpc` 会占用 `bluetooth.BLE().irq(...)` 回调；MicroPython 的 BLE IRQ 只有一个
  回调入口，不要和 `feature_midea` 的 BLE 扫描/连接同时使用（除非自行做 IRQ 分发）。
- 服务端执行代码期间会占用 MicroPython 主任务，与 HTTP/MQTT RPC 一样是同步执行。
- 请求/响应上限 8KB（`_MAX_CODE`），单包按协商 MTU 分片（默认 20 字节，最大 244 字节）。

### 默认 unified 协议（ESP32 与手机一致）

`ble_rpc` 默认使用 unified 协议，ESP32 与手机共用同一套底层约定：

- 128-bit Service/RX/TX UUID：`6d713a20-...` / `6d713a21-...` / `6d713a22-...`
- 4 字节大端长度分帧
- UTF-8 JSON envelope：请求 `{"id","code","timeout"}`，响应
  `{"id","ok","r","stdout","error","elapsed_ms"}`
- ESP32 既可以作为 client 调手机，也可以作为 server 被手机/另一台 ESP32 调用

```python
import ble_rpc as br

# ESP32 作为 client 调手机（默认就是 unified，无需传 profile）
items = br.scan(3)
br.connect(items[0], timeout=10)
print(br.rpc('r=1+1', timeout=5))
print(br.call(code='r=6*7', timeout=8))

# ESP32 作为 server，广播 unified GATT 服务，供手机/ESP32 调用
br.serve()
br.stop()
```

手机侧模块名同样为 `ble_rpc.py`（部署到手机 site-packages），接口对齐为
`serve()/stop()/status()`，可直接 `import ble_rpc as br`。

兼容旧设备：显式传 `profile="esp"` 可使用原 16-bit UUID
`0xFFF0/0xFFF1/0xFFF2`、2 字节小端分帧和原始代码请求；`profile="phone"` 是
`profile="unified"` 的别名。unified 请求上限 16KB、代码上限 8KB、响应上限 16KB；
ESP32 服务端的 `stdout` 当前为空字符串，其余字段与手机侧一致。

## 编译 `.mpy`（可选）

`prebuilt/` 中的 `.mpy` 由对应 `.py` 编译而来，用于降低设备导入时的 RAM 占用。
如需重新生成，可用 MicroPython 的 `mpy-cross`：

```bash
mpy-cross -march=rv32imc -o prebuilt/feature_midea.mpy device/feature_midea.py
mpy-cross -march=rv32imc -o prebuilt/ble_rpc.mpy device/ble_rpc.py
mpy-cross -march=rv32imc -o prebuilt/midea_diag.mpy device/midea_diag.py
```

部署时只复制 `.py` 或 `.mpy` 其中一份到设备根目录，避免同名模块冲突。

## 注意

- `feature_midea.py` 是纯同步实现，不依赖 asyncio；BLE 回调只入队，主线程
  `Engine.pump()` 负责处理。
- 不要将真实 WiFi 密码、设备 topic、token 写入仓库；`boot.py` / `wifi.json` 只保留在设备本地。
- 固件 broker 上限为 5（4 个实测稳定，5 个优化后稳定；8 个暂未启用），详见根目录 `README.md`。
