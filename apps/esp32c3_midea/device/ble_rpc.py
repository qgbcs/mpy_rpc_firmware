# -*- coding: utf-8 -*-
"""ble_rpc.py - ESP32-C3 MicroPython 蓝牙互联 RPC 模块。

两台设备都可通过 BLE 互相发送 RPC 代码并取回结果：
- 服务端：serve() 注册 GATT 服务并广播；收到请求后在固件 rpc 模块的 globals
  中执行代码（与 HTTP/MQTT RPC 同一命名空间），取变量 r 作为结果，回 JSON。
- 客户端：scan() / connect() / rpc() / disconnect()，或 call() 一步完成。
- 协议：2 字节小端长度 + 数据；请求为 UTF-8 代码，响应为 UTF-8 JSON。
  GATT service 0xFFF0 / RX 0xFFF1 write / TX 0xFFF2 notify。
- 不修改 boot.py / WiFi / MQTT 主流程；BLE 控制器沿用 boot.py 的提前激活。
"""
import gc
import json
import time

try:
    import bluetooth
except Exception:
    bluetooth = None
try:
    import micropython
except Exception:
    micropython = None

_SVC_UUID = bluetooth.UUID(0xFFF0) if bluetooth else None
_RX_UUID = bluetooth.UUID(0xFFF1) if bluetooth else None
_TX_UUID = bluetooth.UUID(0xFFF2) if bluetooth else None
_FLAG_WRITE = getattr(bluetooth, 'FLAG_WRITE', 0x0008)
_FLAG_WRITE_NR = getattr(bluetooth, 'FLAG_WRITE_NO_RESPONSE', 0x0004)
_FLAG_NOTIFY = getattr(bluetooth, 'FLAG_NOTIFY', 0x0010)

_IRQ_CENTRAL_CONNECT = 1
_IRQ_CENTRAL_DISCONNECT = 2
_IRQ_GATTS_WRITE = 3
_IRQ_SCAN_RESULT = 5
_IRQ_SCAN_DONE = 6
_IRQ_PERIPHERAL_CONNECT = 7
_IRQ_PERIPHERAL_DISCONNECT = 8
_IRQ_GATTC_SERVICE_RESULT = 9
_IRQ_GATTC_SERVICE_DONE = 10
_IRQ_GATTC_CHARACTERISTIC_RESULT = 11
_IRQ_GATTC_CHARACTERISTIC_DONE = 12
_IRQ_GATTC_DESCRIPTOR_RESULT = 13
_IRQ_GATTC_DESCRIPTOR_DONE = 14
_IRQ_GATTC_WRITE_DONE = 17
_IRQ_GATTC_NOTIFY = 18
_IRQ_GATTC_INDICATE = 19
_IRQ_MTU_EXCHANGED = 21

_UUID_CCCD = 0x2902
_CHUNK_MIN = 20
_CHUNK_MAX = 244
_MAX_CODE = 8192
_ADV_US = 100000
_RX_BUF_SIZE = 1024


def _uuid_eq(uuid, value):
    try:
        value = int(value)
        if isinstance(uuid, int):
            return uuid == value
        if isinstance(uuid, (bytes, bytearray)):
            raw = bytes(uuid)
            if len(raw) == 2:
                return (raw[0] | (raw[1] << 8)) == value
            return False
        short = '%04x' % value
        return short in str(uuid).lower().replace('-', '')
    except Exception:
        return False


def _format_addr(addr):
    return ':'.join('%02X' % b for b in bytes(addr))


def _mac_bytes(text):
    s = str(text).strip().replace(':', '').replace('-', '').replace(' ', '')
    if len(s) != 12:
        return None
    out = bytearray()
    try:
        for i in range(0, 12, 2):
            out.append(int(s[i:i + 2], 16))
    except Exception:
        return None
    return bytes(out)


def _parse_adv(raw):
    name = ''
    has_svc = False
    i = 0
    n = len(raw)
    while i + 1 < n:
        ln = raw[i]
        if ln == 0 or i + 1 + ln > n:
            break
        typ = raw[i + 1]
        data = raw[i + 2:i + 1 + ln]
        if typ == 0x08 or typ == 0x09:
            try:
                name = data.decode()
            except Exception:
                name = ''
        elif typ == 0x02 or typ == 0x03:
            j = 0
            while j + 1 < len(data):
                if data[j] == 0xF0 and data[j + 1] == 0xFF:
                    has_svc = True
                j += 2
        i += 1 + ln
    return name, has_svc


def _id_suffix():
    try:
        import machine
        return ''.join('%02X' % b for b in machine.unique_id())[-4:]
    except Exception:
        return '0000'


def _ticks_left(deadline):
    return time.ticks_diff(deadline, time.ticks_ms()) > 0


def _chunk_size(mtu):
    size = int(mtu) - 3
    if size < _CHUNK_MIN:
        size = _CHUNK_MIN
    if size > _CHUNK_MAX:
        size = _CHUNK_MAX
    return size


class Link:
    def __init__(self):
        self.ble = None
        self.irq_set = False

        # server
        self.srv_on = False
        self.srv_name = ''
        self.srv_rx_handle = None
        self.srv_tx_handle = None
        self.srv_conn = None
        self.srv_mtu = 23
        self.srv_buf = bytearray()
        self.srv_pending = []
        self.srv_scheduled = False
        self.srv_count = 0
        self.srv_err = 0
        self.srv_last = None
        self.srv_log = None
        self.adv_us = _ADV_US

        # client
        self.cli_conn = None
        self.cli_mtu = 23
        self.cli_state = 'idle'
        self.cli_peer = None
        self.cli_rx_handle = None
        self.cli_tx_handle = None
        self.cli_cccd_handle = None
        self.cli_svc_start = None
        self.cli_svc_end = None
        self.cli_buf = bytearray()
        self.cli_resp = None
        self.cli_write_done = False
        self.cli_write_status = None
        self.cli_last_error = None

        # scan
        self.scan_results = {}
        self.scan_done = False
        self.scan_active = False

    # ---------------------------------------------------------- BLE 基础
    def _init_ble(self):
        if bluetooth is None:
            raise OSError('bluetooth unavailable')
        if self.ble is None:
            ble = bluetooth.BLE()
            if not ble.active():
                ble.active(True)
            self.ble = ble
        if not self.irq_set:
            self.ble.irq(self._irq)
            self.irq_set = True
        return self.ble

    def _adv_payload(self, name):
        nb = name.encode()
        if len(nb) > 20:
            nb = nb[:20]
        return b'\x02\x01\x06' + b'\x03\x03\xf0\xff' + bytes([len(nb) + 1, 0x09]) + nb

    def _advertise(self):
        if not self.srv_on or self.ble is None:
            return
        try:
            self.ble.gap_advertise(self.adv_us, self._adv_payload(self.srv_name), connectable=True)
        except Exception as e:
            self.srv_log = 'advertise: %r' % (e,)

    def _adv_stop(self):
        if self.ble is None:
            return
        try:
            self.ble.gap_advertise(None)
        except Exception:
            pass

    # ---------------------------------------------------------- 服务端
    def serve(self, name=None, adv_us=_ADV_US):
        self._init_ble()
        if name is None:
            name = 'BRPC-' + _id_suffix()
        name = str(name)
        if len(name) > 20:
            name = name[:20]
        if self.srv_rx_handle is None:
            handles = self.ble.gatts_register_services((
                (_SVC_UUID, (
                    (_RX_UUID, _FLAG_WRITE | _FLAG_WRITE_NR),
                    (_TX_UUID, _FLAG_NOTIFY),
                )),
            ))
            self.srv_rx_handle, self.srv_tx_handle = handles[0]
            try:
                self.ble.gatts_set_buffer(self.srv_rx_handle, _RX_BUF_SIZE, True)
            except Exception as e:
                self.srv_log = 'set_buffer: %r' % (e,)
        self.srv_on = True
        self.srv_name = name
        self.adv_us = int(adv_us or _ADV_US)
        try:
            self.ble.config(gap_name=name)
        except Exception:
            pass
        self._advertise()
        return self.status()

    def _srv_feed(self, data):
        self.srv_buf.extend(data)
        while True:
            if len(self.srv_buf) < 2:
                return
            total = self.srv_buf[0] | (self.srv_buf[1] << 8)
            if total > _MAX_CODE:
                self.srv_buf = bytearray()
                self.srv_err += 1
                self.srv_log = 'code too long'
                self.srv_pending.append(None)
                self._srv_schedule()
                return
            if len(self.srv_buf) < 2 + total:
                return
            code = bytes(self.srv_buf[2:2 + total])
            self.srv_buf = self.srv_buf[2 + total:]
            self.srv_pending.append(code)
            self._srv_schedule()

    def _srv_schedule(self):
        if self.srv_scheduled:
            return
        self.srv_scheduled = True
        try:
            if micropython is not None:
                micropython.schedule(self._srv_run, 0)
            else:
                self._srv_run(0)
        except Exception as e:
            self.srv_scheduled = False
            self.srv_log = 'schedule: %r' % (e,)

    def _exec_code(self, code):
        try:
            if isinstance(code, (bytes, bytearray)):
                text = bytes(code).decode()
            else:
                text = str(code)
        except Exception as e:
            return {'ok': False, 'error': 'decode: %r' % (e,)}
        g = None
        try:
            import rpc
            g = getattr(rpc, '__dict__', None)
        except Exception:
            g = None
        if not isinstance(g, dict):
            g = {'__name__': 'ble_rpc'}
        if 'r' in g:
            try:
                del g['r']
            except Exception:
                pass
        try:
            exec(text, g, g)
        except Exception as e:
            return {'ok': False, 'error': repr(e)}
        if 'r' not in g:
            return {'ok': True, 'r': 'can not found r in locals()'}
        val = g['r']
        if isinstance(val, str):
            out = val
        else:
            try:
                out = repr(val)
            except Exception:
                out = str(val)
        return {'ok': True, 'r': out}

    def _srv_run(self, _arg):
        while self.srv_pending:
            code = self.srv_pending.pop(0)
            if code is None:
                resp = {'ok': False, 'error': 'code too long'}
            else:
                resp = self._exec_code(code)
            self.srv_last = resp
            self.srv_count += 1
            if not resp.get('ok'):
                self.srv_err += 1
            conn = self.srv_conn
            if conn is None or self.srv_tx_handle is None:
                continue
            try:
                body = json.dumps(resp).encode()
            except Exception as e:
                body = json.dumps({'ok': False, 'error': 'encode: %r' % (e,)}).encode()
            frame = bytes([len(body) & 0xFF, (len(body) >> 8) & 0xFF]) + body
            step = _chunk_size(self.srv_mtu)
            off = 0
            while off < len(frame):
                chunk = frame[off:off + step]
                sent = False
                for _ in range(200):
                    if self.srv_conn is None:
                        break
                    try:
                        self.ble.gatts_notify(conn, self.srv_tx_handle, chunk)
                        sent = True
                        break
                    except OSError as e:
                        self.srv_log = 'notify: %r' % (e,)
                        if not e.args or e.args[0] != 12:
                            break
                        time.sleep_ms(10)
                    except Exception as e:
                        self.srv_log = 'notify: %r' % (e,)
                        break
                if not sent:
                    break
                off += step
                if off < len(frame):
                    time.sleep_ms(2)
        self.srv_scheduled = False
        if self.srv_pending:
            self._srv_schedule()

    # ---------------------------------------------------------- 扫描 / 连接
    def _on_scan_result(self, data):
        try:
            addr_type, addr, _adv_type, rssi, adv = data[0], data[1], data[2], data[3], data[4]
            name, has_svc = _parse_adv(bytes(adv))
            if not has_svc and not name.startswith('BRPC'):
                return
            ab = bytes(addr)
            key = _format_addr(ab)
            old = self.scan_results.get(key)
            if old is not None and old.get('rssi', -999) > rssi:
                return
            self.scan_results[key] = {
                'addr': key,
                'addr_bytes': ab,
                'addr_type': int(addr_type),
                'name': name,
                'rssi': int(rssi),
            }
        except Exception as e:
            self.cli_last_error = 'scan parse: %r' % (e,)

    def scan(self, seconds=3.0, prefix='BRPC'):
        self._init_ble()
        self.scan_results = {}
        self.scan_done = False
        self.scan_active = True
        ms = int(float(seconds) * 1000)
        if ms < 200:
            ms = 200
        try:
            self.ble.gap_scan(ms, 30000, 30000, True)
        except Exception as e:
            self.scan_active = False
            self.scan_done = True
            self.cli_last_error = 'scan: %r' % (e,)
            return []
        deadline = time.ticks_add(time.ticks_ms(), ms + 1500)
        while not self.scan_done and _ticks_left(deadline):
            time.sleep_ms(20)
        if not self.scan_done:
            try:
                self.ble.gap_scan(None)
            except Exception:
                pass
        self.scan_active = False
        out = []
        for item in self.scan_results.values():
            name = item.get('name') or ''
            if prefix and not name.startswith(prefix):
                continue
            out.append(dict(item))
        try:
            out.sort(key=lambda x: -x['rssi'])
        except Exception:
            pass
        return out

    def _resolve(self, target):
        if isinstance(target, dict):
            if 'addr_bytes' in target:
                return int(target.get('addr_type', 0)), bytes(target['addr_bytes'])
            addr = _mac_bytes(target.get('addr', ''))
            if addr is not None:
                return int(target.get('addr_type', 0)), addr
            return None, None
        if isinstance(target, (bytes, bytearray)):
            addr = bytes(target)
            if len(addr) != 6:
                return None, None
            for item in self.scan_results.values():
                if item['addr_bytes'] == addr:
                    return item['addr_type'], addr
            return 0, addr
        if target is None:
            return None, None
        s = str(target).strip()
        best = None
        for item in self.scan_results.values():
            name = item.get('name') or ''
            if name == s or name.startswith(s):
                if best is None or item['rssi'] > best['rssi']:
                    best = item
        if best is not None:
            return best['addr_type'], best['addr_bytes']
        addr = _mac_bytes(s)
        if addr is not None:
            for item in self.scan_results.values():
                if item['addr_bytes'] == addr:
                    return item['addr_type'], addr
            return 0, addr
        return None, None

    def connect(self, target=None, timeout=5.0, scan_seconds=3.0):
        self._init_ble()
        if self.cli_conn is not None or self.cli_state in ('connecting', 'discovering', 'enabling', 'ready'):
            self.disconnect()
        self.cli_last_error = None
        if target is None:
            items = self.scan(scan_seconds)
            if not items:
                self.cli_last_error = 'no BRPC device found'
                return False
            target = items[0]
        addr_type, addr = self._resolve(target)
        if addr is None and isinstance(target, str):
            s = str(target).strip()
            if _mac_bytes(s) is None:
                items = self.scan(scan_seconds, prefix=s)
                if not items:
                    self.cli_last_error = 'device not found: ' + s
                    return False
                target = items[0]
                addr_type, addr = self._resolve(target)
        if addr is None:
            self.cli_last_error = 'bad target'
            return False
        self.cli_peer = _format_addr(addr)
        self.cli_state = 'connecting'
        self.cli_mtu = 23
        self.cli_rx_handle = None
        self.cli_tx_handle = None
        self.cli_cccd_handle = None
        self.cli_svc_start = None
        self.cli_svc_end = None
        self.cli_buf = bytearray()
        self.cli_resp = None
        self.cli_write_done = False
        try:
            self.ble.gap_connect(addr_type, addr)
        except Exception as e:
            self.cli_state = 'idle'
            self.cli_last_error = 'gap_connect: %r' % (e,)
            return False
        deadline = time.ticks_add(time.ticks_ms(), int(float(timeout) * 1000))
        while self.cli_state in ('connecting', 'discovering', 'enabling'):
            if not _ticks_left(deadline):
                if not self.cli_last_error:
                    self.cli_last_error = 'connect timeout'
                break
            time.sleep_ms(20)
        if self.cli_state != 'ready':
            self.disconnect()
            return False
        return True

    def disconnect(self):
        if self.ble is not None and self.cli_conn is not None:
            try:
                self.ble.gap_disconnect(self.cli_conn)
            except Exception:
                pass
            deadline = time.ticks_add(time.ticks_ms(), 500)
            while self.cli_conn is not None and _ticks_left(deadline):
                time.sleep_ms(10)
        self.cli_conn = None
        self.cli_state = 'idle'
        self.cli_buf = bytearray()
        self.cli_resp = None
        self.cli_write_done = False
        self.cli_write_status = None
        if self.cli_last_error == 'disconnected':
            self.cli_last_error = None
        try:
            gc.collect()
        except Exception:
            pass

    # ---------------------------------------------------------- RPC
    def rpc(self, code, timeout=8.0):
        if self.ble is None or self.cli_conn is None or self.cli_state != 'ready':
            return {'ok': False, 'error': 'not connected'}
        if self.cli_rx_handle is None:
            return {'ok': False, 'error': 'rx handle missing'}
        if isinstance(code, str):
            payload = code.encode()
        else:
            payload = bytes(code)
        if len(payload) > _MAX_CODE:
            return {'ok': False, 'error': 'code too long'}
        frame = bytes([len(payload) & 0xFF, (len(payload) >> 8) & 0xFF]) + payload
        self.cli_buf = bytearray()
        self.cli_resp = None
        self.cli_last_error = None
        deadline = time.ticks_add(time.ticks_ms(), int(float(timeout) * 1000))
        step = _chunk_size(self.cli_mtu)
        off = 0
        while off < len(frame):
            chunk = frame[off:off + step]
            self.cli_write_done = False
            self.cli_write_status = None
            try:
                self.ble.gattc_write(self.cli_conn, self.cli_rx_handle, chunk, 1)
            except Exception as e:
                return {'ok': False, 'error': 'write: %r' % (e,)}
            while not self.cli_write_done:
                if self.cli_state != 'ready':
                    return {'ok': False, 'error': self.cli_last_error or 'disconnected'}
                if not _ticks_left(deadline):
                    return {'ok': False, 'error': 'write timeout'}
                time.sleep_ms(5)
            if self.cli_write_status not in (0, None):
                return {'ok': False, 'error': 'write status %s' % (self.cli_write_status,)}
            off += step
        while self.cli_resp is None:
            if self.cli_state != 'ready':
                return {'ok': False, 'error': self.cli_last_error or 'disconnected'}
            if not _ticks_left(deadline):
                return {'ok': False, 'error': 'response timeout'}
            time.sleep_ms(10)
        raw = self.cli_resp
        self.cli_resp = None
        self.cli_buf = bytearray()
        try:
            return json.loads(raw.decode())
        except Exception as e:
            return {'ok': False, 'error': 'bad response: %r' % (e,)}

    def call(self, target=None, code='', timeout=10.0, scan_seconds=3.0, keep=False):
        opened = False
        if self.cli_conn is None or self.cli_state != 'ready':
            if not self.connect(target, timeout=min(float(timeout), 5.0), scan_seconds=scan_seconds):
                return {'ok': False, 'error': self.cli_last_error or 'connect failed'}
            opened = True
        try:
            return self.rpc(code, timeout=timeout)
        finally:
            if opened and not keep:
                self.disconnect()

    # ---------------------------------------------------------- 停止 / 状态
    def stop(self):
        self.srv_on = False
        self._adv_stop()
        if self.ble is not None and self.srv_conn is not None:
            try:
                self.ble.gap_disconnect(self.srv_conn)
            except Exception:
                pass
        self.srv_conn = None
        self.srv_buf = bytearray()
        self.srv_pending = []
        self.disconnect()
        return self.status()

    def status(self):
        mac = None
        if self.ble is not None:
            try:
                mac = _format_addr(self.ble.config('mac')[1])
            except Exception:
                pass
        return {
            'id': 'BRPC-' + _id_suffix(),
            'ble_mac': mac,
            'serve': self.srv_on,
            'name': self.srv_name,
            'srv_conn': self.srv_conn,
            'srv_mtu': self.srv_mtu,
            'srv_count': self.srv_count,
            'srv_err': self.srv_err,
            'srv_last': self.srv_last,
            'srv_log': self.srv_log,
            'client': self.cli_state,
            'peer': self.cli_peer,
            'cli_conn': self.cli_conn,
            'cli_mtu': self.cli_mtu,
            'cli_error': self.cli_last_error,
            'mem_free': gc.mem_free(),
        }

    # ---------------------------------------------------------- IRQ
    def _irq(self, event, data):
        try:
            if event == _IRQ_SCAN_RESULT:
                self._on_scan_result(data)
            elif event == _IRQ_SCAN_DONE:
                self.scan_done = True
                self.scan_active = False
            elif event == _IRQ_CENTRAL_CONNECT:
                self.srv_conn = data[0]
                self.srv_mtu = 23
                self.srv_buf = bytearray()
                self._adv_stop()
            elif event == _IRQ_CENTRAL_DISCONNECT:
                if self.srv_conn is not None and data[0] == self.srv_conn:
                    self.srv_conn = None
                    self.srv_buf = bytearray()
                    self._advertise()
            elif event == _IRQ_MTU_EXCHANGED:
                conn = data[0]
                mtu = int(data[1])
                if conn == self.cli_conn:
                    self.cli_mtu = mtu
                if conn == self.srv_conn:
                    self.srv_mtu = mtu
            elif event == _IRQ_GATTS_WRITE:
                conn, handle = data[0], data[1]
                if self.srv_rx_handle is not None and handle == self.srv_rx_handle:
                    try:
                        chunk = self.ble.gatts_read(handle)
                    except Exception as e:
                        self.srv_log = 'gatts_read: %r' % (e,)
                        chunk = None
                    if chunk:
                        self._srv_feed(bytes(chunk))
            elif event == _IRQ_PERIPHERAL_CONNECT:
                self.cli_conn = data[0]
                self.cli_mtu = 23
                self.cli_state = 'discovering'
                try:
                    self.ble.gattc_exchange_mtu(self.cli_conn)
                except Exception:
                    pass
                try:
                    self.ble.gattc_discover_services(self.cli_conn)
                except Exception as e:
                    self.cli_last_error = 'discover_services: %r' % (e,)
                    self.cli_state = 'error'
            elif event == _IRQ_PERIPHERAL_DISCONNECT:
                if self.cli_conn is not None and data[0] == self.cli_conn:
                    self.cli_conn = None
                    if self.cli_state != 'idle':
                        if not self.cli_last_error:
                            self.cli_last_error = 'disconnected'
                        self.cli_state = 'error'
            elif event == _IRQ_GATTC_SERVICE_RESULT:
                if _uuid_eq(data[3], 0xFFF0):
                    self.cli_svc_start = data[1]
                    self.cli_svc_end = data[2]
            elif event == _IRQ_GATTC_SERVICE_DONE:
                if self.cli_svc_start is None:
                    self.cli_last_error = 'service not found'
                    self.cli_state = 'error'
                else:
                    try:
                        self.ble.gattc_discover_characteristics(
                            self.cli_conn, self.cli_svc_start, self.cli_svc_end)
                    except Exception as e:
                        self.cli_last_error = 'discover_chars: %r' % (e,)
                        self.cli_state = 'error'
            elif event == _IRQ_GATTC_CHARACTERISTIC_RESULT:
                handle = data[2]
                uuid = data[4]
                if _uuid_eq(uuid, 0xFFF1):
                    self.cli_rx_handle = handle
                elif _uuid_eq(uuid, 0xFFF2):
                    self.cli_tx_handle = handle
            elif event == _IRQ_GATTC_CHARACTERISTIC_DONE:
                if self.cli_rx_handle is None or self.cli_tx_handle is None:
                    self.cli_last_error = 'characteristic not found'
                    self.cli_state = 'error'
                else:
                    end = self.cli_svc_end if self.cli_svc_end else self.cli_tx_handle + 4
                    try:
                        self.ble.gattc_discover_descriptors(
                            self.cli_conn, self.cli_tx_handle, end)
                    except Exception as e:
                        self.cli_last_error = 'discover_desc: %r' % (e,)
                        self.cli_state = 'error'
            elif event == _IRQ_GATTC_DESCRIPTOR_RESULT:
                if self.cli_cccd_handle is None and _uuid_eq(data[2], _UUID_CCCD):
                    self.cli_cccd_handle = data[1]
            elif event == _IRQ_GATTC_DESCRIPTOR_DONE:
                if self.cli_cccd_handle is None:
                    self.cli_last_error = 'cccd not found'
                    self.cli_state = 'error'
                else:
                    self.cli_state = 'enabling'
                    self.cli_write_done = False
                    try:
                        self.ble.gattc_write(self.cli_conn, self.cli_cccd_handle, b'\x01\x00', 1)
                    except Exception as e:
                        self.cli_last_error = 'enable notify: %r' % (e,)
                        self.cli_state = 'error'
            elif event == _IRQ_GATTC_WRITE_DONE:
                conn, handle, status = data[0], data[1], data[2]
                if conn != self.cli_conn:
                    return
                if handle == self.cli_cccd_handle and self.cli_state == 'enabling':
                    if status == 0:
                        self.cli_state = 'ready'
                    else:
                        self.cli_last_error = 'cccd status %s' % (status,)
                        self.cli_state = 'error'
                else:
                    self.cli_write_status = status
                    self.cli_write_done = True
            elif event == _IRQ_GATTC_NOTIFY or event == _IRQ_GATTC_INDICATE:
                if data[0] != self.cli_conn:
                    return
                self.cli_buf.extend(bytes(data[2]))
                if self.cli_resp is None and len(self.cli_buf) >= 2:
                    total = self.cli_buf[0] | (self.cli_buf[1] << 8)
                    if len(self.cli_buf) >= 2 + total:
                        self.cli_resp = bytes(self.cli_buf[2:2 + total])
        except Exception as e:
            self.srv_log = 'irq %s: %r' % (event, e)


_link = None


def _get():
    global _link
    if _link is None:
        _link = Link()
    return _link


def serve(name=None, adv_us=_ADV_US):
    return _get().serve(name=name, adv_us=adv_us)


def stop():
    return _get().stop()


def status():
    return _get().status()


def scan(seconds=3.0, prefix='BRPC'):
    return _get().scan(seconds=seconds, prefix=prefix)


def connect(target=None, timeout=5.0, scan_seconds=3.0):
    return _get().connect(target=target, timeout=timeout, scan_seconds=scan_seconds)


def disconnect():
    _get().disconnect()


def rpc(code, timeout=8.0):
    return _get().rpc(code, timeout=timeout)


def call(target=None, code='', timeout=10.0, scan_seconds=3.0, keep=False):
    return _get().call(target=target, code=code, timeout=timeout, scan_seconds=scan_seconds, keep=keep)


def my_name():
    return 'BRPC-' + _id_suffix()
