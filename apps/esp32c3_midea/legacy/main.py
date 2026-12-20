# -*- coding: utf-8 -*-
"""ESP32-C3 空调 HTTP RPC 服务（沿用 mdot 的 /-<代码> 约定）。

用法：把 feature_midea.py / main.py 传到设备，浏览器访问 http://<设备IP>/
也可以只用本地 midea.html（纯 HTTP RPC）：GET /-<urlencode(代码)>

请求示例：
    /-midea.state()
    /-midea.power(1)
    /-await%20midea.temperature(26.5)     # 协程形式也行，默认参数已够用
返回：JSON 字符串（与手机端 feature_midea 的 RPC 一致），失败时 {"ok": false, ...}
"""
import asyncio
import json
import sys
import time

try:
    from microdot_asyncio import Microdot, Response, send_file
except ImportError:
    from microdot import Microdot, Response, send_file

import feature_midea as midea

PORT = 80
_ROOT = None
_CORS = {"Access-Control-Allow-Origin": "*",
         "Access-Control-Allow-Headers": "*",
         "Access-Control-Allow-Methods": "GET, OPTIONS",
         "Cache-Control": "no-store"}

try:
    _probe = asyncio.sleep(0)
    _CORO = type(_probe)
    try:
        _probe.close()      # 只借类型，别留下未 await 的协程
    except Exception:
        pass
except Exception:
    _CORO = None


def _unquote(text):
    """百分号解码（不依赖 urllib，'+' 按空格处理）。"""
    out = bytearray()
    index = 0
    size = len(text)
    while index < size:
        char = text[index]
        if char == "%" and index + 2 < size:
            value = -1
            try:
                value = int(text[index + 1:index + 3], 16)
            except Exception:
                value = -1
            if value >= 0:
                out.append(value)
                index += 3
                continue          # 注意：continue 不能写在 try 里，MicroPython 不支持
        if char == "+":
            out.extend(char.encode())      # '+' 保持原样：RPC 代码里 1+1 很常见，不能当空格
        else:
            out.extend(char.encode())
        index += 1
    return out.decode()


def _is_coro(value):
    """MicroPython 的 async 函数返回 generator，asyncio.sleep 返回 SingletonGenerator，
    统一按 send/throw 判断，别用 isinstance 绑死某个类型。"""
    if isinstance(value, (str, bytes, bytearray, dict, list, tuple, int, float, bool)) or value is None:
        return False
    return hasattr(value, "send") and hasattr(value, "throw")


async def _run_code(source):
    """执行一段 RPC 代码：同步结果直接取，协程结果 await 完再取。"""
    ns = {"midea": midea, "json": json, "time": time, "asyncio": asyncio}
    exec(compile(source, "<rpc>", "exec"), ns)
    result = ns.get("r", "")
    if _is_coro(result):
        result = await result
    return result


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        try:
            return bytes(value).decode()
        except Exception:
            return repr(value)
    return repr(value)


app = Microdot()


@app.route("/<re:-.*:code>", methods=["GET", "OPTIONS"])
async def rpc(request, code=""):
    if request.method == "OPTIONS":
        return Response(body="", status_code=204, headers=_CORS)
    source = _unquote(code[1:])
    if not source.strip():
        source = "r=midea.state()"
    try:
        result = await _run_code(source)
    except Exception as error:
        result = json.dumps({"ok": False, "source": source,
                             "error": "%s: %s" % (type(error).__name__, error)})
    print("[rpc]", source[:60], "->", _text(result)[:120])
    return Response(body=_text(result), status_code=200,
                    headers={"Content-Type": "text/plain; charset=UTF-8"})


@app.route("/favicon.ico")
async def favicon(request):
    return Response(body="", status_code=204)


@app.route("/")
@app.route("/<path:path>")
async def static(request, path=""):
    """静态文件放在本文件同目录；没有 index.html 时返回一个提示页。"""
    import os
    root = _ROOT or ""
    name = path or "index.html"
    full = (root + "/" + name) if root else name
    try:
        if not os.path.exists(full):
            return Response(body="<html><meta charset='utf-8'><h3>美的空调 HTTP RPC</h3>"
                                 "<p>GET /-midea.state() 可直接调用；把 midea.html 放到设备上"
                                 "或用本地文件访问本机即可。</p></html>",
                            status_code=200, headers={"Content-Type": "text/html; charset=UTF-8"})
    except Exception:
        return Response(body="not found", status_code=404)
    response = send_file(full)
    for header, value in _CORS.items():
        response.headers[header] = value
    return response


def _wifi():
    """可选：读同目录 wifi.json（{"ssid": "...", "password": "..."}）连网。

    没这个文件就当我网已经在 boot.py 里配好，直接返回。
    """
    try:
        import network
        wifi = network.WLAN(network.STA_IF)
        if wifi.isconnected():
            print("[wifi] 已连接", wifi.ifconfig()[0])
            return
        import os
        path = (_ROOT or ".") + "/wifi.json"
        if not os.path.exists(path):
            print("[wifi] 未连接且没有 wifi.json，沿用当前网络配置")
            return
        with open(path) as handle:
            conf = json.loads(handle.read())
        wifi.active(True)
        wifi.connect(conf.get("ssid", ""), conf.get("password", ""))
        deadline = time.time() + 20
        while time.time() < deadline and not wifi.isconnected():
            time.sleep(0.5)
        if wifi.isconnected():
            print("[wifi] 连接成功", wifi.ifconfig()[0])
        else:
            print("[wifi] 连接超时")
    except Exception as error:
        print("[wifi] 跳过:", error)


_BOOT_ERROR = None


async def _serve(port=None):
    """带错误记录的服务入口：被 create_task 拉起时异常只记录不静默。"""
    global _BOOT_ERROR
    try:
        await _main(port)
    except BaseException as error:
        _BOOT_ERROR = "%s: %s" % (type(error).__name__, error)
        print("[serve]", _BOOT_ERROR)


async def _main(port=None):
    port = int(port or PORT)
    _wifi()
    midea.init()
    try:
        addr = None
        import network
        addr = network.WLAN(network.STA_IF).ifconfig()[0]
    except Exception:
        addr = None
    print("[http] http://%s:%d/   RPC 例: /-midea.state()" % (addr or "0.0.0.0", port))
    await app.start_server(host="0.0.0.0", port=port, debug=False)


def main(port=None):
    global _ROOT
    try:
        import os
        _ROOT = os.path.dirname(os.path.abspath(__file__))
    except Exception:
        _ROOT = ""
    print("=" * 40)
    print("美的空调 BLE（ESP32-C3 MicroPython）")
    print("C3 版 feature_midea：协议/帧/RPC 与手机端一致，传输层换成 bluetooth")
    print("=" * 40)
    try:
        asyncio.run(_main(port))
    except AttributeError:
        loop = asyncio.get_event_loop()
        loop.create_task(_main(port))
        loop.run_forever()


if __name__ == "__main__":
    main()
