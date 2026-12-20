# legacy — 旧独立 HTTP RPC 实现

这里的文件来自原 `esp32c3_midea` 项目，在固件内置 `rpc` 之前用于独立提供 HTTP RPC：

- `mdot.py` / `mdot.mpy`：单文件 asyncio HTTP/WS 服务（旧模块名 `mdot`）
- `main.py`：基于 microdot 的 HTTP RPC 服务
- `http_rpc.py`：不依赖 microdot 的极简 asyncio HTTP RPC 服务

使用本仓库固件（`firmware.bin`）时，这些文件已被内置 `rpc` 模块取代，**不需要部署到设备**；
保留在此仅用于对照协议行为或在不带自定义固件的设备上临时使用。

部署新应用请参考上级目录 [README.md](../README.md) 的 `device/`、`web/` 和 `prebuilt/`。
