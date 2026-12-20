# -*- coding: utf-8 -*-
"""ESP32-C3 空调 HTTP RPC 服务（极简 asyncio 实现，不依赖 microdot）。

C3 上 WiFi(~110KB) 与 BLE(~58KB) 抢内存，microdot 那一套太占，这里只保留
协议要用的东西：GET /-<urlencode(代码)> 执行并返回结果，带 CORS，够本地 HTML 用。

示例：
    /-midea.state()
    /-midea.scan(8)
    /-midea.power(1)
"""
import asyncio
import json
import time

import feature_midea as midea

PORT = 80

_CORS = ("Access-Control-Allow-Origin: *\r\n"
         "Access-Control-Allow-Headers: *\r\n"
         "Access-Control-Allow-Methods: GET, OPTIONS\r\n")


def _unquote(text):
    """百分号解码（'+' 保持原样，RPC 代码里 1+1 不能被当空格）。"""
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
                continue
        out.extend(char.encode())
        index += 1
    return out.decode()


def _is_coro(value):
    if isinstance(value, (str, bytes, bytearray, dict, list, tuple, int, float, bool)) or value is None:
        return False
    return hasattr(value, "send") and hasattr(value, "throw")


async def _run_code(source):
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


async def _write(writer, status, body, content_type="text/plain; charset=UTF-8", extra=""):
    head = ("HTTP/1.0 %s\r\nContent-Type: %s\r\n%s%s"
            "Connection: close\r\nContent-Length: %d\r\n\r\n"
            % (status, content_type, _CORS, extra, len(body)))
    await writer.awrite(head.encode())
    if body:
        await writer.awrite(body.encode() if isinstance(body, str) else body)
    try:
        await writer.aclose()
    except Exception:
        pass


async def _client(reader, writer):
    try:
        line = await reader.readline()
        if not line:
            await writer.aclose()
            return
        method = "GET"
        path = "/"
        parts = line.split(b" ")
        if len(parts) >= 2:
            method = parts[0].decode()
            path = parts[1].decode()
        # 丢掉请求头
        count = 0
        while count < 40:
            header = await reader.readline()
            if not header or header == b"\r\n" or header == b"\n":
                break
            count += 1
        if method == "OPTIONS":
            await _write(writer, "204 No Content", "")
            return
        if path.startswith("/-"):
            source = _unquote(path[2:]) or "r=midea.state()"
            try:
                result = await _run_code(source)
                body = _text(result)
                status = "200 OK"
            except Exception as error:
                body = json.dumps({"ok": False, "source": source,
                                   "error": "%s: %s" % (type(error).__name__, error)})
                status = "200 OK"
            print("[rpc]", source[:50], "->", body[:80])
            await _write(writer, status, body)
            return
        if path == "/" or path.startswith("/index"):
            await _write(writer, "200 OK",
                         "<meta charset='utf-8'><h3>美的空调 HTTP RPC</h3>"
                         "<p>GET /-midea.state()</p>", "text/html; charset=UTF-8")
            return
        await _write(writer, "404 Not Found", "not found")
    except Exception as error:
        print("[http] 请求异常:", error)
        try:
            await writer.aclose()
        except Exception:
            pass


class _Server:
    """只包一层：start_server 返回的 server 需要一直持有，否则可能被回收。"""

    def __init__(self):
        self.server = None


_SERVER = _Server()


def _wifi():
    try:
        import network
        sta = network.WLAN(network.STA_IF)
        if sta.isconnected():
            print("[wifi] 已连接", sta.ifconfig()[0])
    except Exception as error:
        print("[wifi] 跳过:", error)


async def _main(port=None):
    port = int(port or PORT)
    _wifi()
    midea.init()
    try:
        import gc
        gc.collect()
        print("[mem]", gc.mem_free())
    except Exception:
        pass
    _SERVER.server = await asyncio.start_server(_client, "0.0.0.0", port)
    print("[http] 0.0.0.0:%d  /-midea.state()" % port)


def main(port=None):
    print("=" * 30)
    print("美的空调 BLE -> HTTP（ESP32-C3）")
    print("=" * 30)
    try:
        asyncio.run(_main(port))
    except AttributeError:
        loop = asyncio.get_event_loop()
        loop.create_task(_main(port))
        loop.run_forever()


if __name__ == "__main__":
    main()
