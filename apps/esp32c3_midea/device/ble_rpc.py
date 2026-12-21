# -*- coding: utf-8 -*-
"""ble_rpc.py - ESP32-C3 MicroPython 蓝牙互联 RPC 模块。

默认使用 unified 协议（ESP32 与手机完全一致）：
- 服务端：serve() 注册 128-bit GATT 服务并广播；收到 JSON 请求后在固件 rpc
  模块的 globals 中执行代码（与 HTTP/MQTT RPC 同一命名空间），回 JSON。
- 客户端：scan() / connect() / rpc() / disconnect()，或 call() 一步完成。
- 协议：4 字节大端长度 + UTF-8 JSON envelope；service 6d713a20-... /
  RX 6d713a21-... write / TX 6d713a22-... notify；请求 id/code/timeout，
  响应 id/ok/r/stdout/error/elapsed_ms。
- 兼容旧设备：显式传 profile="esp" 可使用原 16-bit 0xFFF0/0xFFF1/0xFFF2、
  2 字节小端分帧和原始代码请求；profile="phone" 是 unified 的别名。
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
_MAX_REQ_PHONE = 16384
_MAX_RESP_PHONE = 16384
_ADV_US = 100000
_RX_BUF_SIZE = 1024

_PHONE_SVC_STR = '6d713a20-2b7e-4f1a-9f0d-6c1f2a3b4c5d'
_PHONE_RX_STR = '6d713a21-2b7e-4f1a-9f0d-6c1f2a3b4c5d'
_PHONE_TX_STR = '6d713a22-2b7e-4f1a-9f0d-6c1f2a3b4c5d'

_ESP_PROFILE = {
    'name': 'esp',
    'svc': 0xFFF0,
    'rx': 0xFFF1,
    'tx': 0xFFF2,
    'frame': 'le16',
    'max_code': _MAX_CODE,
}
_UNIFIED_PROFILE = {
    'name': 'unified',
    'svc': _PHONE_SVC_STR,
    'rx': _PHONE_RX_STR,
    'tx': _PHONE_TX_STR,
    'frame': 'be32',
    'max_code': _MAX_CODE,
    'max_req': _MAX_REQ_PHONE,
    'max_resp': _MAX_RESP_PHONE,
}


def _get_profile(profile):
    if profile is None:
        return _UNIFIED_PROFILE
    if isinstance(profile, dict):
        return profile
    key = str(profile).strip().lower()
    if key in ('phone', 'unified', 'ble'):
        return _UNIFIED_PROFILE
    if key in ('esp', 'legacy'):
        return _ESP_PROFILE
    raise ValueError('unknown profile: %r' % (profile,))


def _uuid_bytes(value):
    try:
        if isinstance(value, int):
            return bytes((value & 0xFF, (value >> 8) & 0xFF))
        if isinstance(value, (bytes, bytearray)):
            return bytes(value)
        return bytes(bluetooth.UUID(str(value)))
    except Exception:
        return None


def _uuid_eq(uuid, value):
    try:
        target = _uuid_bytes(value)
        if target is None:
            return False
        if isinstance(uuid, int):
            if isinstance(value, int):
                return uuid == value
            if len(target) == 2:
                return uuid == (target[0] | (target[1] << 8))
            return False
        raw = bytes(uuid)
        return (raw == target or raw[::-1] == target or
                raw == target[::-1] or raw[::-1] == target[::-1])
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


def _parse_adv(raw, profile=None):
    name = ''
    has_svc = False
    profile = profile or _UNIFIED_PROFILE
    target = profile.get('svc')
    target_b = _uuid_bytes(target)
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
        elif typ == 0x06 or typ == 0x07:
            if target_b and len(target_b) == 16:
                j = 0
                while j + 16 <= len(data):
                    chunk = data[j:j + 16]
                    if chunk == target_b or chunk[::-1] == target_b:
                        has_svc = True
                    j += 16
        elif typ == 0x02 or typ == 0x03:
            if isinstance(target, int):
                j = 0
                while j + 1 < len(data):
                    if (data[j] == (target & 0xFF) and
                            data[j + 1] == ((target >> 8) & 0xFF)):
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
        self.srv_profile = _UNIFIED_PROFILE
        self._gatt_profile_name = None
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
        self.cli_profile = _UNIFIED_PROFILE
        self.req_id = 0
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
        if self.srv_profile.get('frame') == 'be32':
            # 128-bit service UUID + flags 占 21 字节，名称最多再放 8 字节（总 31）
            svc_b = _uuid_bytes(self.srv_profile.get('svc'))
            payload = b'\x02\x01\x06' + bytes([17, 0x07]) + svc_b
            nb = name.encode()[:8]
            if nb:
                payload += bytes([len(nb) + 1, 0x09]) + nb
            return payload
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
    def _reset_ble(self):
        self._adv_stop()
        if self.ble is not None:
            try:
                if self.srv_conn is not None:
                    self.ble.gap_disconnect(self.srv_conn)
            except Exception:
                pass
            try:
                if self.cli_conn is not None:
                    self.ble.gap_disconnect(self.cli_conn)
            except Exception:
                pass
            try:
                self.ble.active(False)
            except Exception:
                pass
        self.ble = None
        self.irq_set = False
        self.srv_conn = None
        self.srv_rx_handle = None
        self.srv_tx_handle = None
        self.srv_buf = bytearray()
        self.srv_pending = []
        self.srv_scheduled = False
        self._gatt_profile_name = None
        self.cli_conn = None
        self.cli_state = 'idle'
        self.cli_buf = bytearray()
        self.cli_resp = None

    def serve(self, name=None, adv_us=_ADV_US, profile='unified'):
        prof = _get_profile(profile)
        if self._gatt_profile_name is not None and self._gatt_profile_name != prof.get('name'):
            self._reset_ble()
        self.srv_profile = prof
        self._init_ble()
        if name is None:
            name = 'BRPC-' + _id_suffix()
        name = str(name)
        if len(name) > 20:
            name = name[:20]
        if self.srv_rx_handle is None:
            handles = self.ble.gatts_register_services((
                (bluetooth.UUID(prof['svc']), (
                    (bluetooth.UUID(prof['rx']), _FLAG_WRITE | _FLAG_WRITE_NR),
                    (bluetooth.UUID(prof['tx']), _FLAG_NOTIFY),
                )),
            ))
            self.srv_rx_handle, self.srv_tx_handle = handles[0]
            self._gatt_profile_name = prof.get('name')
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
        is_phone = self.srv_profile.get('frame') == 'be32'
        while True:
            if is_phone:
                if len(self.srv_buf) < 4:
                    return
                total = ((self.srv_buf[0] << 24) | (self.srv_buf[1] << 16) |
                         (self.srv_buf[2] << 8) | self.srv_buf[3])
                max_req = self.srv_profile.get('max_req', _MAX_REQ_PHONE)
                if total > max_req:
                    self.srv_buf = bytearray()
                    self.srv_err += 1
                    self.srv_log = 'request too long'
                    self.srv_pending.append(None)
                    self._srv_schedule()
                    return
                if len(self.srv_buf) < 4 + total:
                    return
                payload = bytes(self.srv_buf[4:4 + total])
                self.srv_buf = self.srv_buf[4 + total:]
            else:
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
                payload = bytes(self.srv_buf[2:2 + total])
                self.srv_buf = self.srv_buf[2 + total:]
            self.srv_pending.append(payload)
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
            payload = self.srv_pending.pop(0)
            is_phone = self.srv_profile.get('frame') == 'be32'
            req_id = None
            t0 = time.ticks_ms()
            if is_phone:
                if payload is None:
                    resp = {'id': None, 'ok': False, 'r': None, 'stdout': '',
                            'error': 'request too long', 'elapsed_ms': 0}
                else:
                    try:
                        req = json.loads(payload.decode())
                        req_id = req.get('id')
                        code = req.get('code')
                        if not isinstance(code, str) or not code.strip():
                            raise ValueError('code is required')
                    except Exception as e:
                        resp = {'id': req_id, 'ok': False, 'r': None, 'stdout': '',
                                'error': 'bad request: %r' % (e,), 'elapsed_ms': 0}
                    else:
                        res = self._exec_code(code)
                        resp = {
                            'id': req_id,
                            'ok': bool(res.get('ok')),
                            'r': res.get('r'),
                            'stdout': res.get('stdout') or '',
                            'error': res.get('error'),
                            'elapsed_ms': time.ticks_diff(time.ticks_ms(), t0),
                        }
            else:
                if payload is None:
                    resp = {'ok': False, 'error': 'code too long'}
                else:
                    resp = self._exec_code(payload)
            self.srv_last = resp
            self.srv_count += 1
            if not resp.get('ok'):
                self.srv_err += 1
            conn = self.srv_conn
            if conn is None or self.srv_tx_handle is None:
                continue
            if is_phone:
                try:
                    body = json.dumps(resp).encode()
                except Exception as e:
                    body = json.dumps({'id': req_id, 'ok': False, 'r': None,
                                       'stdout': '', 'error': 'encode: %r' % (e,),
                                       'elapsed_ms': 0}).encode()
                max_resp = self.srv_profile.get('max_resp', _MAX_RESP_PHONE)
                if len(body) > max_resp:
                    resp['r'] = str(resp.get('r'))[:1000] if resp.get('r') is not None else None
                    resp['stdout'] = (resp.get('stdout') or '')[:1000]
                    resp['error'] = 'response truncated (%d bytes)' % len(body)
                    resp['truncated'] = True
                    body = json.dumps(resp).encode()
                n = len(body)
                frame = bytes([(n >> 24) & 0xFF, (n >> 16) & 0xFF,
                               (n >> 8) & 0xFF, n & 0xFF]) + body
            else:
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
            name, has_svc = _parse_adv(bytes(adv), self.cli_profile)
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

    def scan(self, seconds=3.0, prefix='BRPC', profile='unified'):
        prof = _get_profile(profile)
        self.cli_profile = prof
        if prof.get('frame') == 'be32' and prefix == 'BRPC':
            prefix = None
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

    def connect(self, target=None, timeout=None, scan_seconds=3.0, profile='unified'):
        prof = _get_profile(profile)
        self.cli_profile = prof
        if timeout is None:
            timeout = 10.0 if prof.get('frame') == 'be32' else 5.0
        self._init_ble()
        if self.cli_conn is not None or self.cli_state in ('connecting', 'discovering', 'enabling', 'ready'):
            self.disconnect()
        self.cli_last_error = None
        default_prefix = 'BRPC' if self.cli_profile.get('frame') == 'le16' else None
        if target is None:
            items = self.scan(scan_seconds, prefix=default_prefix, profile=self.cli_profile)
            if not items:
                self.cli_last_error = 'no BRPC device found'
                return False
            target = items[0]
        addr_type, addr = self._resolve(target)
        if addr is None and isinstance(target, str):
            s = str(target).strip()
            if _mac_bytes(s) is None:
                items = self.scan(scan_seconds, prefix=default_prefix, profile=self.cli_profile)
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
    def rpc(self, code, timeout=8.0, profile='unified'):
        self.cli_profile = _get_profile(profile)
        if self.ble is None or self.cli_conn is None or self.cli_state != 'ready':
            return {'ok': False, 'error': 'not connected'}
        if self.cli_rx_handle is None:
            return {'ok': False, 'error': 'rx handle missing'}
        is_phone = self.cli_profile.get('frame') == 'be32'
        if isinstance(code, str):
            code_text = code
            raw_code = code.encode()
        else:
            raw_code = bytes(code)
            try:
                code_text = raw_code.decode()
            except Exception:
                code_text = None
        if len(raw_code) > self.cli_profile.get('max_code', _MAX_CODE):
            return {'ok': False, 'error': 'code too long'}
        req_id = None
        if is_phone:
            if code_text is None:
                return {'ok': False, 'error': 'code must be utf-8'}
            self.req_id += 1
            req_id = self.req_id
            try:
                payload = json.dumps({
                    'id': req_id,
                    'code': code_text,
                    'timeout': timeout,
                }).encode()
            except Exception as e:
                return {'ok': False, 'error': 'encode: %r' % (e,)}
            n = len(payload)
            frame = bytes([(n >> 24) & 0xFF, (n >> 16) & 0xFF,
                           (n >> 8) & 0xFF, n & 0xFF]) + payload
        else:
            payload = raw_code
            n = len(payload)
            frame = bytes([n & 0xFF, (n >> 8) & 0xFF]) + payload
        self.cli_buf = bytearray()
        self.cli_resp = None
        self.cli_last_error = None
        wait_seconds = float(timeout) + (2.0 if is_phone else 0.0)
        deadline = time.ticks_add(time.ticks_ms(), int(wait_seconds * 1000))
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
            resp = json.loads(raw.decode())
        except Exception as e:
            return {'ok': False, 'error': 'bad response: %r' % (e,)}
        if req_id is not None and isinstance(resp, dict) and resp.get('id') != req_id:
            return {'ok': False, 'error': 'id mismatch'}
        return resp

    def call(self, target=None, code='', timeout=10.0, scan_seconds=3.0, keep=False, profile='unified'):
        prof = _get_profile(profile)
        self.cli_profile = prof
        opened = False
        if self.cli_conn is None or self.cli_state != 'ready':
            connect_timeout = min(float(timeout), 10.0 if self.cli_profile.get('frame') == 'be32' else 5.0)
            if not self.connect(target, timeout=connect_timeout,
                                scan_seconds=scan_seconds, profile=prof):
                return {'ok': False, 'error': self.cli_last_error or 'connect failed'}
            opened = True
        try:
            return self.rpc(code, timeout=timeout, profile=prof)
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
        self.cli_profile = _UNIFIED_PROFILE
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
            'srv_profile': self.srv_profile.get('name'),
            'name': self.srv_name,
            'srv_conn': self.srv_conn,
            'srv_mtu': self.srv_mtu,
            'srv_count': self.srv_count,
            'srv_err': self.srv_err,
            'srv_last': self.srv_last,
            'srv_log': self.srv_log,
            'client': self.cli_state,
            'cli_profile': self.cli_profile.get('name'),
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
                if _uuid_eq(data[3], self.cli_profile.get('svc')):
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
                if _uuid_eq(uuid, self.cli_profile.get('rx')):
                    self.cli_rx_handle = handle
                elif _uuid_eq(uuid, self.cli_profile.get('tx')):
                    self.cli_tx_handle = handle
            elif event == _IRQ_GATTC_CHARACTERISTIC_DONE:
                if self.cli_rx_handle is None or self.cli_tx_handle is None:
                    self.cli_last_error = 'characteristic not found'
                    self.cli_state = 'error'
                else:
                    end = self.cli_tx_handle + 8
                    if self.cli_svc_end and self.cli_svc_end < end:
                        end = self.cli_svc_end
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
                if self.cli_resp is None:
                    if self.cli_profile.get('frame') == 'be32':
                        if len(self.cli_buf) >= 4:
                            total = ((self.cli_buf[0] << 24) | (self.cli_buf[1] << 16) |
                                     (self.cli_buf[2] << 8) | self.cli_buf[3])
                            max_resp = self.cli_profile.get('max_resp', _MAX_RESP_PHONE)
                            if total > max_resp:
                                self.cli_last_error = 'response too long'
                                self.cli_buf = bytearray()
                                self.cli_state = 'error'
                            elif len(self.cli_buf) >= 4 + total:
                                self.cli_resp = bytes(self.cli_buf[4:4 + total])
                    elif len(self.cli_buf) >= 2:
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


def serve(name=None, adv_us=_ADV_US, profile='unified'):
    return _get().serve(name=name, adv_us=adv_us, profile=profile)


def stop():
    return _get().stop()


def status():
    return _get().status()


def scan(seconds=3.0, prefix='BRPC', profile='unified'):
    return _get().scan(seconds=seconds, prefix=prefix, profile=profile)


def connect(target=None, timeout=None, scan_seconds=3.0, profile='unified'):
    return _get().connect(target=target, timeout=timeout,
                          scan_seconds=scan_seconds, profile=profile)


def disconnect():
    _get().disconnect()


def rpc(code, timeout=8.0, profile='unified'):
    return _get().rpc(code, timeout=timeout, profile=profile)


def call(target=None, code='', timeout=10.0, scan_seconds=3.0, keep=False, profile='unified'):
    return _get().call(target=target, code=code, timeout=timeout,
                       scan_seconds=scan_seconds, keep=keep, profile=profile)


def phone_scan(seconds=3.0):
    return _get().scan(seconds=seconds, prefix=None, profile='unified')


def phone_connect(target=None, timeout=10.0, scan_seconds=3.0):
    return _get().connect(target=target, timeout=timeout,
                          scan_seconds=scan_seconds, profile='unified')


def phone_rpc(code, timeout=8.0):
    return _get().rpc(code, timeout=timeout, profile='unified')


def phone_call(target=None, code='', timeout=10.0, scan_seconds=3.0, keep=False):
    return _get().call(target=target, code=code, timeout=timeout,
                       scan_seconds=scan_seconds, keep=keep, profile='unified')


def my_name():
    return 'BRPC-' + _id_suffix()
