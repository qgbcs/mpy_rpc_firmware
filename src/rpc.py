# rpc.py - 固件内置 HTTP/WS/MQTT RPC 配置与生命周期 shim（冻结进固件）
# 主模块名: rpc（唯一对外模块名）。
import gc, os, sys, time
from _rpc import (run as _run, stop, stat, reset_stat,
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
MAX_BROKERS = 5
_config_path = RPC_JSON
_active_key = DEFAULT_KEY
_active_port = 80
_active_rc = None

_ALIASES = None  # 首次 config_set 时按需构建，减少启动期常驻堆占用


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


def _parse_broker_list(raw, strict=False):
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        if strict:
            raise ValueError('broker list must be a string or list')
        return []
    out = []
    seen = set()
    for item in raw:
        spec = _parse_broker(item)
        if not spec:
            if strict:
                raise ValueError('invalid broker: %r' % (item,))
            continue
        k = _broker_key(spec)
        if k not in seen:
            seen.add(k)
            out.append(spec)
    return out


def _merge_specs(base, extra):
    out = list(base)
    seen = set([_broker_key(b) for b in out])
    for b in extra:
        k = _broker_key(b)
        if k not in seen:
            seen.add(k)
            out.append(b)
    return out


def _default_config(mid):
    return {
        'request_topic': mid,
        'mqtt_reply_topic': DEFAULT_REPLY_TOPIC,
        'broker_list': list(DEFAULT_BROKERS),
        'key': DEFAULT_KEY,
        'http_port': 80,
        'http_enable': True,
        'mqtt_enable': True,
        'client_id': 'c3rpc-' + mid[-6:].lower(),
    }


def _read_doc(path, mid, with_text=True):
    try:
        with open(path) as f:
            text = f.read()
    except OSError:
        return None, None
    import json
    try:
        doc = json.loads(text)
        if not isinstance(doc, dict):
            raise ValueError('root must be object')
        if with_text:
            return doc, text
        return doc, None
    except Exception as e:
        raise ValueError(str(e))


def _write_json(path, doc):
    import json
    text = json.dumps(doc) + '\n'
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        f.write(text)
    try:
        os.remove(path)
    except OSError:
        pass
    try:
        os.rename(tmp, path)
    except Exception:
        with open(path, 'w') as f:
            f.write(text)
        try:
            os.remove(tmp)
        except OSError:
            pass
    return text


def _load_config():
    """读取配置；首次运行自动创建默认 /rpc.json；坏 JSON 降级不阻塞启动。"""
    mid = machine_id()
    try:
        doc, _ = _read_doc(_config_path, mid, False)
    except Exception as e:
        print('[rpc] rpc.json:', e)
        return {'http_enable': True, 'http_port': 80, 'key': DEFAULT_KEY,
                'mqtt_enable': False}, mid
    if doc is None:
        doc = _default_config(mid)
        try:
            _write_json(_config_path, doc)
        except Exception as e:
            print('[rpc] create rpc.json:', e)
        return doc, mid
    return doc, mid


def _resolve_config(cfg, mid, strict=False):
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

    # broker 语义与 rpc_config.py 对齐：
    # - 有 broker_list/brokers：base=该列表，再合并 broker_list_add
    # - 只有 broker_list_add（旧固件模板/兼容）：把 broker_list_add 当 base
    # - 都没有：使用默认公共 broker
    legacy_add = False
    if cfg.get('broker_list') is not None:
        base = _parse_broker_list(cfg.get('broker_list'), strict)
    elif cfg.get('brokers') is not None:
        base = _parse_broker_list(cfg.get('brokers'), strict)
    elif cfg.get('broker_list_add') is not None:
        base = _parse_broker_list(cfg.get('broker_list_add'), strict)
        legacy_add = True
    else:
        base = list(DEFAULT_BROKERS)
    brokers = list(base)
    if not legacy_add:
        brokers = _merge_specs(brokers, _parse_broker_list(cfg.get('broker_list_add'), strict))
    dels = _parse_broker_list(cfg.get('broker_list_del'))
    if dels:
        dset = set([_broker_key(b) for b in dels])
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
    if len(brokers) > MAX_BROKERS:
        if strict:
            raise ValueError('too many brokers (max %d)' % MAX_BROKERS)
        print('[rpc] too many brokers, truncated to %d' % MAX_BROKERS)
        brokers = brokers[:MAX_BROKERS]
    out['brokers'] = brokers
    return out


def _apply_config():
    global _active_key, _active_port, _active_rc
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
            print('[rpc] mqtt:', e)
    else:
        try:
            mqtt_stop()
        except Exception:
            pass
    _active_rc = {
        'path': _config_path,
        'machine_id': mid,
        'request_topic': rc['topic'],
        'mqtt_reply_topic': rc['reply_topic'],
        'brokers': list(rc['brokers']),
        'n_brokers': len(rc['brokers']),
        'max_brokers': MAX_BROKERS,
        'key': rc['key'],
        'http_port': rc['http_port'],
        'http_enable': rc['http_enable'],
        'mqtt_enable': rc['mqtt_enable'],
        'client_id': rc['client_id'],
    }
    return _active_rc


def config_get():
    """返回当前生效的 rpc 配置（含兼容别名键，均为独立副本）。"""
    if _active_rc is None:
        _apply_config()
    out = dict(_active_rc)
    brokers = list(_active_rc['brokers'])
    out['brokers'] = brokers
    out['broker_list'] = list(brokers)
    out['topic'] = _active_rc['request_topic']
    out['reply_topic'] = _active_rc['mqtt_reply_topic']
    out['http_key'] = _active_rc['key']
    return out


def _normalize_updates(kwargs):
    global _ALIASES
    if _ALIASES is None:
        _ALIASES = {
            'broker_list': 'broker_list', 'brokers': 'broker_list', 'bl': 'broker_list',
            'broker_list_add': 'broker_list_add', 'add_broker': 'broker_list_add',
            'add_brokers': 'broker_list_add', 'broker_add': 'broker_list_add',
            'badd': 'broker_list_add', 'add': 'broker_list_add',
            'broker_list_del': 'broker_list_del', 'del_broker': 'broker_list_del',
            'del_brokers': 'broker_list_del', 'broker_del': 'broker_list_del',
            'bdel': 'broker_list_del', 'del': 'broker_list_del',
            'request_topic': 'request_topic', 'topic': 'request_topic',
            't': 'request_topic', 'q': 'request_topic', 'request': 'request_topic',
            'mqtt_reply_topic': 'mqtt_reply_topic', 'reply_topic': 'mqtt_reply_topic',
            'rt': 'mqtt_reply_topic',
            'key': 'key', 'http_key': 'key', 'k': 'key',
            'http_port': 'http_port', 'port': 'http_port',
            'http_enable': 'http_enable',
            'mqtt_enable': 'mqtt_enable',
            'client_id': 'client_id', 'cid': 'client_id',
            'broker_list_no': 'broker_list_no',
            'request_topic_map': 'request_topic_map',
        }
    upd = {}
    for k, v in kwargs.items():
        canon = _ALIASES.get(k)
        if canon is None:
            continue  # 不认识的键忽略，与 rpc.json 读取行为一致
        if canon in ('broker_list', 'broker_list_add', 'broker_list_del'):
            lst = _parse_broker_list(v, True)
            if len(lst) > MAX_BROKERS:
                raise ValueError('too many brokers (max %d)' % MAX_BROKERS)
            upd[canon] = lst
        elif canon in ('request_topic', 'mqtt_reply_topic'):
            if not isinstance(v, str) or not v.strip():
                raise ValueError('%s must be non-empty string' % canon)
            upd[canon] = v.strip()
        elif canon == 'key':
            if not isinstance(v, str):
                raise ValueError('key must be string')
            s = v.strip().lstrip('/')
            if not s:
                s = DEFAULT_KEY
            if len(s) > 31:
                raise ValueError('key too long (max 31)')
            upd[canon] = s
        elif canon == 'http_port':
            try:
                p = int(v)
            except Exception:
                raise ValueError('http_port must be int 1..65535')
            if p < 1 or p > 65535:
                raise ValueError('http_port must be int 1..65535')
            upd[canon] = p
        elif canon in ('http_enable', 'mqtt_enable'):
            upd[canon] = _as_bool(v, False)
        elif canon == 'client_id':
            if not isinstance(v, str) or not v.strip() or len(v.strip()) > 31:
                raise ValueError('client_id must be 1..31 chars')
            upd[canon] = v.strip()
        elif canon in ('broker_list_no', 'request_topic_map'):
            if v is not None and not isinstance(v, dict):
                raise ValueError('%s must be dict or None' % canon)
            upd[canon] = v
    return upd


def _merge_doc(doc, upd, mid):
    if 'request_topic' in upd:
        doc['request_topic'] = upd['request_topic']
        doc.pop('topic', None)
        rmap = doc.get('request_topic_map')
        if isinstance(rmap, dict):
            for k in (mid, mid.split('_', 1)[-1]):
                rmap.pop(k, None)
            if not rmap:
                doc.pop('request_topic_map', None)
    if 'mqtt_reply_topic' in upd:
        doc['mqtt_reply_topic'] = upd['mqtt_reply_topic']
        doc.pop('reply_topic', None)
    if 'key' in upd:
        doc['key'] = upd['key']
        doc.pop('http_key', None)
    if 'http_port' in upd:
        doc['http_port'] = upd['http_port']
    if 'http_enable' in upd:
        doc['http_enable'] = upd['http_enable']
    if 'mqtt_enable' in upd:
        doc['mqtt_enable'] = upd['mqtt_enable']
    if 'client_id' in upd:
        doc['client_id'] = upd['client_id']
    if 'request_topic_map' in upd:
        if upd['request_topic_map'] is None:
            doc.pop('request_topic_map', None)
        else:
            doc['request_topic_map'] = upd['request_topic_map']
    if 'broker_list_no' in upd:
        if upd['broker_list_no'] is None:
            doc.pop('broker_list_no', None)
        else:
            doc['broker_list_no'] = upd['broker_list_no']
    if 'broker_list' in upd:
        doc['broker_list'] = upd['broker_list']
        for k in ('brokers', 'broker_list_add', 'broker_list_del', 'broker_list_no'):
            doc.pop(k, None)
    if 'broker_list_add' in upd:
        existing = _parse_broker_list(doc.get('broker_list_add'))
        added = upd['broker_list_add']
        doc['broker_list_add'] = _merge_specs(existing, added)
        if doc.get('broker_list_del') is not None:
            aset = set([_broker_key(b) for b in added])
            left = [b for b in _parse_broker_list(doc.get('broker_list_del'))
                    if _broker_key(b) not in aset]
            if left:
                doc['broker_list_del'] = left
            else:
                doc.pop('broker_list_del', None)
    if 'broker_list_del' in upd:
        deleted = upd['broker_list_del']
        existing = _parse_broker_list(doc.get('broker_list_del'))
        doc['broker_list_del'] = _merge_specs(existing, deleted)
        if doc.get('broker_list_add') is not None:
            dset = set([_broker_key(b) for b in doc['broker_list_del']])
            doc['broker_list_add'] = [b for b in _parse_broker_list(doc.get('broker_list_add'))
                                      if _broker_key(b) not in dset]
    return doc


def config_set(path=None, force_write=False, **kwargs):
    """运行时修改 rpc 配置：合并更新 -> 校验 -> 写回 rpc.json -> 立即生效。

    示例:
        rpc.config_set(add_broker='192.168.1.20:1883')
        rpc.config_set(key='k9', http_port=8080, mqtt_enable=False)
        rpc.config_set(broker_list=['192.168.1.20:1883', 'broker.emqx.io:1883'])
        rpc.config_set(del_broker='test.mosquitto.org:1883')
        rpc.config_set(request_topic='my/topic', mqtt_reply_topic='my/reply')
    """
    global _config_path
    if path is not None:
        if not isinstance(path, str) or not path.startswith('/'):
            raise ValueError('path must be absolute path')
        _config_path = path
    if not kwargs:
        return config_get()
    upd = _normalize_updates(kwargs)
    if not upd:
        return config_get()
    mid = machine_id()
    old_text = None
    try:
        doc, old_text = _read_doc(_config_path, mid)
    except Exception:
        if not force_write:
            raise ValueError('rpc.json is not valid JSON; use force_write=True to overwrite')
        doc = _default_config(mid)
    if doc is None:
        doc = _default_config(mid)
    _merge_doc(doc, upd, mid)
    _resolve_config(doc, mid, strict=True)
    _write_json(_config_path, doc)
    try:
        _apply_config()
        return config_get()
    except Exception:
        # 应用失败回滚文件
        try:
            if old_text is None:
                os.remove(_config_path)
            else:
                with open(_config_path, 'w') as f:
                    f.write(old_text)
            _apply_config()
        except Exception:
            pass
        raise


# 兼容 rpc_config.py / 旧调用命名
rpc_config_set = config_set
rpc_config = config_set
set_config = config_set
set_rpc_config = config_set
rpc_conf_set = config_set
get_config = config_get
rpc_config_get = config_get
get_rpc_config = config_get
rpc_conf_get = config_get


def reload(path=None):
    """重新读取 rpc.json 并热应用。"""
    global _config_path
    if path is not None:
        if not isinstance(path, str) or not path.startswith('/'):
            raise ValueError('path must be absolute path')
        _config_path = path
    _apply_config()
    return config_get()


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
            print('[rpc] wifi:', e)
    if port is None:
        return _run()
    http_config(port, True, _active_key)
    return _run()


_apply_config()
try:
    globals()['rpc'] = sys.modules.get('rpc', sys.modules.get(__name__))
except Exception:
    pass
