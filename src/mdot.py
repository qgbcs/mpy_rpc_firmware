# mdot.py - 固件内置 HTTP/WS/MQTT RPC 入口与 rpc.json 配置加载
import gc, os, sys, time
from _mdot import (run as _run, stop, stat, reset_stat,
                   ws_send_all, mqtt_start, mqtt_stop, http_config,
                   _bind_globals)

ws_handler = None
_bind_globals(globals())

RPC_JSON = '/rpc.json'
DEFAULT_KEY = '-'
DEFAULT_REPLY_TOPIC = 'sys/device/response'
DEFAULT_BROKERS = [
    'broker.mqtt-dashboard.com:1883',
    'broker.emqx.io:1883',
    'test.mosquitto.org:1883',
]
_active_key = DEFAULT_KEY
_active_port = 80


def machine_id():
    """设备机器 ID：ESP32C3_ + 芯片唯一 ID（MAC）大写十六进制。"""
    try:
        import machine
        uid = machine.unique_id()
        return 'ESP32C3_' + ''.join(['%02X' % b for b in uid])
    except Exception:
        return 'ESP32C3_UNKNOWN'


def _as_bool(v, default=False):
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return v != 0
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ('1', 'true', 'yes', 'on'):
            return True
        if s in ('0', 'false', 'no', 'off', ''):
            return False
    return default


def _parse_broker(entry):
    if isinstance(entry, dict):
        host = entry.get('host')
        port = entry.get('port', 1883)
        if not isinstance(host, str):
            return None
        try:
            port = int(port)
        except Exception:
            port = 1883
    elif isinstance(entry, (list, tuple)):
        if not entry:
            return None
        host = str(entry[0]).strip()
        port = 1883
        if len(entry) > 1:
            try:
                port = int(entry[1])
            except Exception:
                port = 1883
    elif isinstance(entry, str):
        s = entry.strip()
        if not s:
            return None
        if '://' in s:
            s = s.split('://', 1)[1]
        if '@' in s:
            s = s.rsplit('@', 1)[1]
        host = s
        port = 1883
        if ':' in s:
            h, p = s.rsplit(':', 1)
            if p.isdigit():
                host, port = h, int(p)
    else:
        return None
    host = host.strip().strip('[]')
    if not host or port < 1 or port > 65535:
        return None
    return '%s:%d' % (host, port)


def _broker_key(spec):
    try:
        if ':' in spec:
            h, p = spec.rsplit(':', 1)
            return (h.lower(), int(p))
        return (spec.lower(), 1883)
    except Exception:
        return (spec.lower(), 1883)


def _default_config(mid):
    return {
        'request_topic': mid,
        'mqtt_reply_topic': DEFAULT_REPLY_TOPIC,
        'broker_list_add': list(DEFAULT_BROKERS),
        'key': DEFAULT_KEY,
        'http_port': 80,
        'http_enable': True,
        'mqtt_enable': True,
        'client_id': 'c3rpc-' + mid[-6:].lower(),
    }


def _load_config():
    """读取 /rpc.json；首次运行自动创建默认配置；坏 JSON 降级不阻塞启动。"""
    mid = machine_id()
    try:
        with open(RPC_JSON) as f:
            text = f.read()
    except OSError:
        cfg = _default_config(mid)
        try:
            import json
            with open(RPC_JSON, 'w') as f:
                f.write(json.dumps(cfg))
                f.write('\n')
        except Exception as e:
            print('[mdot] create rpc.json:', e)
        return cfg, mid
    try:
        import json
        cfg = json.loads(text)
        if not isinstance(cfg, dict):
            raise ValueError('root must be object')
        return cfg, mid
    except Exception as e:
        print('[mdot] rpc.json:', e)
        return {'http_enable': True, 'http_port': 80, 'key': DEFAULT_KEY,
                'mqtt_enable': False}, mid


def _resolve_config(cfg, mid):
    out = {}
    # topic 优先级：request_topic_map[机器ID] > topic > request_topic > 机器ID
    topic = None
    rmap = cfg.get('request_topic_map')
    if isinstance(rmap, dict):
        for k in (mid, mid.split('_', 1)[-1]):
            v = rmap.get(k)
            if isinstance(v, str) and v.strip():
                topic = v.strip()
                break
    if not topic:
        v = cfg.get('topic')
        if isinstance(v, str) and v.strip():
            topic = v.strip()
    if not topic:
        v = cfg.get('request_topic')
        if isinstance(v, str) and v.strip() and v.strip() != '=':
            topic = v.strip()
    if not topic:
        topic = mid
    out['topic'] = topic

    rt = cfg.get('mqtt_reply_topic')
    if not isinstance(rt, str) or not rt.strip():
        rt = cfg.get('reply_topic')
    if not isinstance(rt, str) or not rt.strip():
        rt = DEFAULT_REPLY_TOPIC
    out['reply_topic'] = rt.strip()

    port = cfg.get('http_port', 80)
    try:
        port = int(port)
    except Exception:
        port = 80
    if port < 1 or port > 65535:
        port = 80
    out['http_port'] = port
    out['http_enable'] = _as_bool(cfg.get('http_enable', True), True)

    key = cfg.get('key')
    if not isinstance(key, str) or not key:
        key = cfg.get('http_key')
    if not isinstance(key, str) or not key:
        key = DEFAULT_KEY
    key = key.strip().lstrip('/')
    if not key:
        key = DEFAULT_KEY
    out['key'] = key[:31]

    out['mqtt_enable'] = _as_bool(cfg.get('mqtt_enable', True), True)
    cid = cfg.get('client_id')
    if not isinstance(cid, str) or not cid.strip() or len(cid.strip()) > 31:
        cid = 'c3rpc-' + mid[-6:].lower()
    out['client_id'] = cid.strip()

    raw = None
    for k in ('broker_list_add', 'broker_list', 'brokers'):
        if k in cfg and cfg.get(k) is not None:
            raw = cfg.get(k)
            break
    if raw is None:
        raw = list(DEFAULT_BROKERS)
    if isinstance(raw, str):
        raw = [raw]
    brokers = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            spec = _parse_broker(item)
            if spec and spec not in brokers:
                brokers.append(spec)
    dels = cfg.get('broker_list_del')
    if isinstance(dels, (list, tuple)) and brokers:
        dset = set()
        for item in dels:
            spec = _parse_broker(item)
            if spec:
                dset.add(_broker_key(spec))
        if dset:
            brokers = [b for b in brokers if _broker_key(b) not in dset]
    # broker_list_no: 与 rpc_config.filter_broker_list(module="server") 对齐
    no = cfg.get('broker_list_no')
    if isinstance(no, dict) and brokers:
        blocked = set()
        for k, mods in no.items():
            if not isinstance(k, str) or not isinstance(mods, (list, tuple)):
                continue
            if 'server' not in mods and 'device' not in mods:
                continue
            spec = _parse_broker(k)
            if spec:
                blocked.add(_broker_key(spec))
        if blocked:
            brokers = [b for b in brokers if _broker_key(b) not in blocked]
    out['brokers'] = brokers[:3]
    return out


def _apply_config():
    global _active_key, _active_port
    cfg, mid = _load_config()
    rc = _resolve_config(cfg, mid)
    _active_key = rc['key']
    _active_port = rc['http_port']
    http_config(rc['http_port'], rc['http_enable'], rc['key'])
    if rc['http_enable']:
        _run()
    if rc['mqtt_enable'] and rc['brokers']:
        try:
            mqtt_start(rc['topic'], rc['brokers'], rc['reply_topic'], rc['client_id'])
        except Exception as e:
            print('[mdot] mqtt:', e)
    else:
        try:
            mqtt_stop()
        except Exception:
            pass
    return rc


def reload():
    """重新读取 /rpc.json 并热应用（HTTP 端口/key、MQTT 配置）。"""
    return _apply_config()


def run(port=None, host=None, wifi=None):
    if wifi:
        try:
            import network, json
            sta = network.WLAN(network.STA_IF)
            if not sta.isconnected():
                with open('/wifi.json') as f:
                    c = json.load(f)
                sta.active(True)
                sta.connect(c.get('ssid', ''), c.get('password', ''))
                for _ in range(40):
                    if sta.isconnected():
                        break
                    time.sleep_ms(500)
        except Exception as e:
            print('[mdot] wifi:', e)
    if port is None:
        return _run()
    http_config(port, True, _active_key)
    return _run()


_apply_config()
