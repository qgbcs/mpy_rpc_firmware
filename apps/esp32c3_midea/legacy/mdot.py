# -*- coding: utf-8 -*-
"""mdot.py - ESP32-C3 / MicroPython v1.29 单文件极简 HTTP 服务（替代 mdot+microdot）

只依赖固件自带的 asyncio/socket/hashlib，目标：导入 + 单请求峰值 <= 20KB。

对外约定（与旧 mdot 一致）：
    GET /-<代码>      代码同步 exec，取变量 r，非 str 用 repr；text/plain + CORS
                      例：/-r=1%2B1             -> 2
                          /-r=__import__('gc').mem_free()
                          /-                      -> 内存状态（r=stat()）
    GET /token        {"token": ""}（ttyd 页面用）
    GET /ws           WebSocket 回声（可选 ws_handler 接管，做 UART 桥）
    GET /             静态文件，/ -> index.html，其余按路径返回，404 兜底
    OPTIONS *         204 + CORS
    半包/扫描器       首行 KEEP0 秒、请求头 KEEP 秒内发不完直接断开（本任务内超时，
                      不从别的 task 关连接——那样对端收不到 FIN，fd 也一直被占）

启动：
    import mdot        # 导入即启动（兼容 boot.py 里只有 import mdot）
    mdot.run()         # 或显式启动
    mdot.run(wifi=True)# 未联网时读 /wifi.json 连接（BLE 应用务必先初始化 BLE）
    python mdot.py     # 放到设备当 main.py 时自动启动并尝试 wifi.json

测内存（不启动服务）：
    exec(open('mdot.py').read(), {'__name__': 'mdot_probe'})
"""
import asyncio
import gc
import os
import sys
import time

try:
    import select                      # 半包超时用 poll，缺了也不影响主流程
except ImportError:
    select = None

try:
    import ubinascii as binascii
except ImportError:
    import binascii

try:
    import hashlib
except ImportError:
    hashlib = None

__version__ = "1.0"

HOST = "0.0.0.0"
PORT = 80
ROOT = ""          # 静态文件根目录（"" 即当前目录 /）
LOG = 1            # 1: 每个请求打印一行（含 free/low 峰值）
KEEP = 5           # 请求头读完超时（秒），防半包长期占用 socket
KEEP0 = 3          # 首行超时（秒）：正常客户端毫秒级就发，慢的别占着 fd
MAX_LINE = 2048    # 请求行上限，超了回 414
MAX_WS = 1024      # 单帧上限，超了关连接（1009）
CHUNK = 1024       # 静态文件分块，峰值就是这一块

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

S200 = b"200 OK"
S204 = b"204 No Content"
S400 = b"400 Bad Request"
S404 = b"404 Not Found"
S414 = b"414 URI Too Long"
S500 = b"500 Internal Server Error"
TEXT = b"text/plain; charset=utf-8"
HTML = b"text/html; charset=utf-8"
JSON = b"application/json"
RAW = b"application/octet-stream"

CT = {"html": HTML, "htm": HTML,
      "js": b"text/javascript", "css": b"text/css",
      "json": JSON, "map": JSON,
      "txt": TEXT, "svg": b"image/svg+xml",
      "ico": b"image/x-icon", "png": b"image/png",
      "jpg": b"image/jpeg", "jpeg": b"image/jpeg",
      "gif": b"image/gif", "wasm": b"application/wasm",
      "woff2": b"font/woff2"}

_S = None                                   # start_server 返回值，必须一直被引用
WS = []                                     # 活跃 websocket（broadcast 用）
ws_handler = None                           # 可选 async 回调(data)，替代回声
STAT = {"free": 0, "low": 0, "req": 0, "err": 0, "reap": 0}


# ------------------------------------------------------------------ 内存统计
def _mem():
    try:
        v = gc.mem_free()
    except Exception:
        return 0
    if not STAT["low"] or v < STAT["low"]:
        STAT["low"] = v
    STAT["free"] = v
    return v


def reset_stat():
    try:
        gc.collect()          # 先收垃圾，low 才是真实压力
    except Exception:
        pass
    STAT["low"] = 0
    STAT["req"] = 0
    STAT["err"] = 0
    STAT["reap"] = 0
    return _mem()


def stat():
    """内存/计数快照（不主动初始化 WiFi，避免打乱 BLE 先行的顺序）。"""
    _mem()
    d = {"free": STAT["free"], "low": STAT["low"],
         "req": STAT["req"], "err": STAT["err"], "reap": STAT["reap"],
         "port": PORT, "ver": __version__}
    try:
        import esp32
        d["idf"] = esp32.idf_heap_info(4)
    except Exception:
        pass
    if "network" in sys.modules:
        try:
            d["ip"] = sys.modules["network"].WLAN(0).ifconfig()[0]
        except Exception:
            pass
    return d


# ------------------------------------------------------------------ 工具
def unquote(s):
    """百分号解码；'+' 保持原样（RPC 里 1+1 很常见）。"""
    if "%" not in s:
        return s
    out = bytearray()
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        if c == "%" and i + 2 < n:
            try:
                out.append(int(s[i + 1:i + 3], 16))
                i += 3
                continue
            except Exception:
                pass
        out.extend(c.encode())
        i += 1
    try:
        return out.decode()
    except Exception:
        return s


def _dec(b):
    try:
        return b.decode()
    except Exception:
        return "?"


def _ctype(name):
    i = name.rfind(".")
    if i >= 0:
        return CT.get(name[i + 1:].lower(), RAW)
    return RAW


def _text(v):
    if isinstance(v, str):
        return v
    if isinstance(v, (bytes, bytearray)):
        try:
            return bytes(v).decode()
        except Exception:
            return repr(v)
    return repr(v)


def _ms():
    try:
        return time.ticks_ms()
    except Exception:
        return 0


def _dt(t):
    try:
        return time.ticks_diff(time.ticks_ms(), t)
    except Exception:
        return 0


def _poller(w, ev):
    """给连接 socket 建 poll；拿不到 socket 就返回 None（降级成不超时）。"""
    if select is None:
        return None
    try:
        p = select.poll()
        p.register(w.s, ev)
        return p
    except Exception:
        return None


async def _line(reader, p, dl):
    """带 deadline 的 readline：没数据就等，超时返回 None。

    必须在本任务里等：从别的 task 关 writer 并不会真正断开连接
    （实测对端收不到 FIN，socket 也一直被占），半包会拖死整个服务。
    """
    while p is not None:
        try:
            if p.poll(0):
                break
        except Exception:
            break
        try:
            if getattr(reader, "buf", None):   # 上一行多读进缓冲了
                break
        except Exception:
            pass
        if _dt(dl) >= 0:
            return None
        await asyncio.sleep_ms(20)
    try:
        return await reader.readline()
    except Exception:
        return None


def _head(status, ctype, n, extra=b""):
    return (b"HTTP/1.1 " + status + b"\r\nContent-Type: " + ctype +
            b"\r\nContent-Length: " + str(n).encode() +
            b"\r\nAccess-Control-Allow-Origin: *" +
            b"\r\nAccess-Control-Allow-Headers: *" +
            b"\r\nAccess-Control-Allow-Methods: GET, OPTIONS" +
            b"\r\nCache-Control: no-store\r\n" + extra +
            b"Connection: close\r\n\r\n")


async def _body(w, status, ctype, body, head_only=False, extra=b""):
    if isinstance(body, str):
        body = body.encode()
    try:
        n = len(body)
    except Exception:
        body = repr(body).encode()
        n = len(body)
    await w.awrite(_head(status, ctype, n, extra))
    if n and not head_only:
        await w.awrite(body)
    _mem()


async def _file(w, name, head_only=False):
    full = ROOT + name
    try:
        size = os.stat(full)[6]
        f = open(full, "rb")
    except Exception:
        await _body(w, S404, HTML,
                   "<meta charset='utf-8'><h3>404 Not Found</h3><p>" + name + "</p>",
                   head_only)
        return 404
    await w.awrite(_head(S200, _ctype(name), size))
    if head_only:
        f.close()
        return 200
    left = size
    try:
        while left > 0:
            b = f.read(CHUNK if left > CHUNK else left)
            if not b:
                break
            left -= len(b)
            await w.awrite(b)
            del b
    finally:
        f.close()
        _mem()
    return 200


# ------------------------------------------------------------------ RPC
async def _rpc(w, raw, head_only=False):
    src = unquote(raw)
    if not src.strip():
        src = "r=stat()"
    ns = {}
    _mem()
    try:
        co = compile(src, "<rpc>", "exec")
        _mem()
        exec(co, globals(), ns)          # globals/locals 分离：r 取自 ns
        if "r" in ns:
            r = _text(ns["r"])
        else:
            r = "can not found r in locals()"
    except Exception as e:
        r = repr(e)
    _mem()
    if LOG:
        print("[mdot] rpc", src[:48], "->", r[:60])
    await _body(w, S200, TEXT, r, head_only)
    return 200


# ------------------------------------------------------------------ WebSocket
async def _ws_send(w, op, data):
    n = len(data)
    if n < 126:
        h = bytes((0x80 | op, n))
    elif n < 65536:
        h = bytes((0x80 | op, 126, n >> 8, n & 0xFF))
    else:
        h = bytes((0x80 | op, 127)) + n.to_bytes(8, "big")
    await w.awrite(h)
    if n:
        await w.awrite(data)


async def ws_send_all(data, op=1):
    """给所有 ws 客户端推送（UART->WS 之类），失败的剔除。"""
    if isinstance(data, str):
        data = data.encode()
    dead = []
    for w in WS:
        try:
            await _ws_send(w, op, data)
        except Exception:
            dead.append(w)
    for w in dead:
        try:
            WS.remove(w)
        except ValueError:
            pass


async def _ws(reader, writer, key):
    if hashlib is None:
        await _body(writer, S500, TEXT, "no hashlib")
        return 500
    try:
        acc = binascii.b2a_base64(hashlib.sha1(key + GUID).digest()).strip()
        await writer.awrite(b"HTTP/1.1 101 Switching Protocols\r\n"
                            b"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                            b"Sec-WebSocket-Accept: " + acc + b"\r\n\r\n")
    except Exception as e:
        await _body(writer, S500, TEXT, repr(e))
        return 500
    WS.append(writer)
    if LOG:
        print("[mdot] ws+", len(WS))
    try:
        while True:
            f = await reader.readexactly(2)
            op = f[0] & 0x0F
            n = f[1] & 0x7F
            if n == 126:
                n = int.from_bytes(await reader.readexactly(2), "big")
            elif n == 127:
                n = int.from_bytes(await reader.readexactly(8), "big")
            m = await reader.readexactly(4) if (f[1] & 0x80) else None
            if n > MAX_WS:                       # 超长帧：回 1009 再关（先丢载荷防 RST）
                await _ws_send(writer, 8, b"\x03\xf1")
                left = n if n < 8192 else 8192
                while left > 0:
                    k = left if left < 512 else 512
                    try:
                        await reader.readexactly(k)
                    except Exception:
                        break
                    left -= k
                break
            d = await reader.readexactly(n) if n else b""
            if m:                                # 解掩码
                d = bytearray(d)
                i = 0
                while i < n:
                    d[i] ^= m[i & 3]
                    i += 1
            if op == 8:                          # close
                await _ws_send(writer, 8, b"")
                break
            if op == 9:                          # ping -> pong
                await _ws_send(writer, 10, d)
                continue
            if op == 10:                         # pong
                continue
            if ws_handler:                       # 应用接管（如 UART 桥）
                await ws_handler(d)
            elif op == 1:
                await _ws_send(writer, 1, d)
            else:
                await _ws_send(writer, 2, d)
    except Exception:                            # 断线/半包：静默降级
        pass
    finally:
        try:
            WS.remove(writer)
        except ValueError:
            pass
        if LOG:
            print("[mdot] ws-", len(WS))
    return 101


# ------------------------------------------------------------------ HTTP
async def _client(reader, writer):
    t0 = _ms()
    method = b"?"
    target = b"?"
    code = 0
    dl = t0 + KEEP * 1000                        # 整个请求头的绝对截止时间
    p = _poller(writer, select.POLLIN if select else 0)
    try:
        line = await _line(reader, p, t0 + KEEP0 * 1000)   # 首行卡得紧些
        if line is None:
            STAT["reap"] += 1
            if LOG:
                print("[mdot] drop half-open")
            return
        if not line:
            return
        if len(line) > MAX_LINE:
            await _body(writer, S414, TEXT, "uri too long")
            code = 414
            return
        parts = line.split(b" ")
        if len(parts) < 2:
            await _body(writer, S400, TEXT, "bad request")
            code = 400
            return
        method = parts[0]
        target = parts[1]
        path = target.split(b"?", 1)[0]
        key = None
        n = 0
        while n < 32:                            # 头部上限，防刷
            h = await _line(reader, p, dl)
            if h is None:                        # 头部半包
                STAT["reap"] += 1
                return
            if not h or h == b"\r\n" or h == b"\n":
                break
            n += 1
            if not key and h[:18].lower() == b"sec-websocket-key:":
                key = h[18:].strip()
        p = None                                 # 头读完了，后面交给 ws/直读
        _mem()
        if method == b"OPTIONS":
            await _body(writer, S204, TEXT, b"")
            code = 204
        elif path == b"/ws":
            if key:
                code = await _ws(reader, writer, key)
            else:
                await _body(writer, S400, TEXT, "websocket key missing")
                code = 400
        elif path == b"/token":
            await _body(writer, S200, JSON, '{"token": ""}')
            code = 200
        elif path.startswith(b"/-"):
            try:
                src = path[2:].decode()
            except Exception:
                await _body(writer, S400, TEXT, "bad url")
                code = 400
                return
            code = await _rpc(writer, src, method == b"HEAD")
        else:
            name = _dec(path)
            if not name or name == "/":
                name = "/index.html"
            elif ".." in name:
                await _body(writer, S404, HTML, "404")
                code = 404
                return
            code = await _file(writer, unquote(name), method == b"HEAD")
    except Exception as e:                       # 边缘功能绝不拖垮主流程
        STAT["err"] += 1
        if LOG:
            print("[mdot] err", repr(e))
        try:
            await _body(writer, S500, TEXT, repr(e))
        except Exception:
            pass
        code = 500
    finally:
        try:
            await writer.aclose()
        except Exception:
            pass
        STAT["req"] += 1
        _mem()
        if LOG:
            print("[mdot] %s %s %d %dms free=%d low=%d" %
                  (_dec(method), _dec(target)[:48], code, _dt(t0),
                   STAT["free"], STAT["low"]))


# ------------------------------------------------------------------ 启动
def wifi_connect(spec=True):
    """spec: True=读 /wifi.json；(ssid, pwd)；{"ssid":..,"password":..}。
    注意：BLE 应用必须先初始化 BLE，再调用本函数/run(wifi=...)。"""
    try:
        import network
        sta = network.WLAN(network.STA_IF)
        if sta.isconnected():
            return sta.ifconfig()[0]
        if spec is True or spec is None:
            try:
                import json
                with open(ROOT + "/wifi.json") as f:
                    c = json.loads(f.read())
                ssid = c.get("ssid")
                pwd = c.get("password", "")
            except Exception as e:
                print("[mdot] wifi.json", e)
                return None
        elif isinstance(spec, dict):
            ssid = spec.get("ssid")
            pwd = spec.get("password", "")
        else:
            ssid = spec[0]
            pwd = spec[1]
        if not ssid:
            return None
        sta.active(True)
        sta.connect(ssid, pwd)
        for _ in range(40):
            if sta.isconnected():
                break
            time.sleep_ms(500)
        if sta.isconnected():
            ip = sta.ifconfig()[0]
            print("[mdot] wifi", ip)
            return ip
        print("[mdot] wifi timeout")
    except Exception as e:                       # 配置/硬件问题只降级
        print("[mdot] wifi skip", e)


async def _serve(port, host):
    global _S
    _S = await asyncio.start_server(_client, host, port, backlog=8)
    gc.collect()
    _mem()
    print("[mdot] v%s http://%s:%d/ free=%d low=%d" %
          (__version__, host, port, STAT["free"], STAT["low"]))
    try:
        import esp32
        print("[mdot] idf", esp32.idf_heap_info(4))
    except Exception:
        pass
    while True:
        await asyncio.sleep(60)


def run(port=None, host=None, wifi=None):
    global PORT, HOST
    if port:
        PORT = port
    if host:
        HOST = host
    if wifi:
        wifi_connect(wifi)
    try:
        asyncio.run(_serve(PORT, HOST))
    except AttributeError:                       # 老固件没有 asyncio.run
        loop = asyncio.get_event_loop()
        loop.create_task(_serve(PORT, HOST))
        loop.run_forever()
    except Exception as e:
        print("[mdot] serve", e)


def stop():
    global _S
    try:
        _S.close()
    except Exception:
        pass
    _S = None
    return True


# 旧 mdot 的 RPC 里常见 M.xxx()；已加载就直接引用，不额外占内存
try:
    if "M" in sys.modules:
        M = sys.modules["M"]
    if "feature_midea" in sys.modules:
        midea = sys.modules["feature_midea"]
except Exception:
    pass

_mem()

# 导入即启动（boot.py 只有 import mdot 时保持原行为）；
# 以其它名字加载（mdot_probe）只定义 API，方便量导入内存。
if __name__ == "mdot":
    try:
        run()
    except Exception as e:
        print("[mdot] start", e)
elif __name__ == "__main__":
    try:
        run(wifi=True)
    except Exception as e:
        print("[mdot] start", e)
