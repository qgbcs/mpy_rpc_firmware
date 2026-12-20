# -*- coding: utf-8 -*-
"""美的空调 BLE 直连 —— ESP32-C3 / MicroPython 版。

严格按手机端 ``plugins/python_feature/feature_midea.py``（ble_midea 包）移植：
- 密码学：HKDF-SHA256（rootKey）、P-256 ECDH（sessionKey）、AES-128-CCM（tag 8 / nonce 8）；
- 三层帧：conn(AA 55 LEN SEQ TYPE body CHK) / security(CMD SEQ LEN body) / biz(TYPE LEN 00 body CHK)；
- 握手：T1 getVersion -> C1(openID6, rootKey) -> C2(空) -> C3(pub64||Cipher(advertisData)) -> 业务 C4；
- 业务：查询帧 0x41 / 控制帧 0x40 / 状态帧 0xC0（含 crc8_854）/ 属性帧 0xB0/0xB1；
- 对外 RPC 函数名与返回口径（JSON 字符串）与手机端完全一致。

与手机端唯一的差别是传输层：手机端走 Java 桥（Android BLE），这里走 MicroPython
``bluetooth``（BLE Central），GATT 特征与手机桥一致：
    SVC 0000ffa0 / WRITE 0000ffa1 / NOTIFY 0000ffa2 / CCCD 00002902，MTU 首选 247。

线程模型：纯同步，不 import asyncio（C3 上 WiFi 与 BLE 抢内存，asyncio 那套太贵）。
BLE 中断只往队列里塞事件/字节，主线程用 ``Engine.pump()`` 排空队列并重发；
RPC 函数全程阻塞（扫描/连接/握手/下发都在一次调用内跑完），直接给设备的
``/-<代码>`` 同步 exec 用，返回 JSON 字符串。
"""
import json
import os
import time

try:
    import gc
except Exception:
    gc = None

try:
    import hashlib
except Exception:      # 极端裁剪固件
    hashlib = None
try:
    import cryptolib     # ESP32-C3 硬件 AES（CCM 只用到 ECB 单块加密）
except Exception:
    cryptolib = None

_LOG = ""
_SCAN_SECONDS = 10.0
_PREFERRED_MTU = 247


# ============================================================ 基础工具

def _log(where, error):
    # 只留最后一条：C3 上堆很紧，list 里几十条字符串不值当
    global _LOG
    _LOG = "%s: %s: %s" % (where, type(error).__name__, error)
    print(_LOG[:200])


def _trace(message):
    print(message)


def _stamp():
    try:
        item = time.localtime()
        return "%02d:%02d:%02d" % (item[3], item[4], item[5])
    except Exception:
        return "--:--:--"


def _hex(data):
    return "".join("%02x" % (item & 0xFF) for item in data)


def _rpc(payload):
    # MicroPython 的 json 不支持 ensure_ascii 参数，汉字原样输出（UTF-8）
    return json.dumps(payload)


# 单调时钟：本项目跑的这块固件 time 模块没有 monotonic（实测 AttributeError），
# 退回 ticks_ms（毫秒，约 12 天回绕一次，对一次连接的生命周期足够）。
try:
    _now = time.monotonic
except AttributeError:
    def _now():
        return time.ticks_ms() * 0.001


# ============================================================ 随机数

def _rand_bytes(count):
    try:
        return os.urandom(count)
    except Exception as error:
        _log("urandom", error)
        import random
        return bytes(bytearray(random.getrandbits(8) for _ in range(count)))


def _randbelow(limit):
    """与 secrets.randbelow 等价的拒绝采样（MicroPython 的 int 没有 bit_length）。"""
    if limit <= 0:
        return 0
    bits = 0
    temp = limit
    while temp:
        bits += 1
        temp >>= 1
    size = (bits + 7) // 8
    while True:
        value = int.from_bytes(_rand_bytes(size), "big") >> (size * 8 - bits)
        if value < limit:
            return value


def _token_bytes(count):
    return _rand_bytes(count)


# ============================================================ SHA-256 / HMAC / HKDF

def _sha256(data):
    return hashlib.sha256(bytes(data)).digest()


def _hmac_sha256(key, msg):
    """纯 Python HMAC-SHA256：固件不一定带 hmac 模块，这里自给自足。"""
    block = 64
    key = bytes(key)
    if len(key) > block:
        key = _sha256(key)
    key = key + b"\x00" * (block - len(key))
    inner = bytes(bytearray((item ^ 0x36) for item in key))
    outer = bytes(bytearray((item ^ 0x5C) for item in key))
    return _sha256(outer + _sha256(inner + bytes(msg)))


def hkdf_sha256(ikm, salt, info, length):
    if not salt:
        salt = b"\x00" * 32
    prk = _hmac_sha256(salt, ikm)
    out, block, counter = b"", b"", 1
    while len(out) < length:
        block = _hmac_sha256(prk, block + info + bytes([counter]))
        out += block
        counter += 1
    return out[:length]


def derive_root_key(advertis_data):
    return hkdf_sha256(bytes(advertis_data), b"", b"midea_bleapp", 16)


# ============================================================ AES-128（硬件 cryptolib）

_ROUND_CACHE = {}


def _round_keys(key):
    """拿一个 ECB 模式的 AES 句柄（CCM 只需要单块加密，CTR/MAC 自己在上面拼）。

    C3 固件带 cryptolib（硬件 AES），比纯 Python 快一个数量级，还省下
    256 字节 S 盒常量和一片字节码；句柄很小，按 key 缓存避免重复初始化。
    """
    key = bytes(key)
    handle = _ROUND_CACHE.get(key)
    if handle is not None:
        return handle
    if cryptolib is None:
        raise OSError("error")
    if len(_ROUND_CACHE) > 4:
        _ROUND_CACHE.clear()
    handle = cryptolib.aes(key, 1)
    _ROUND_CACHE[key] = handle
    return handle


def _aes_encrypt_block(handle, block):
    return handle.encrypt(bytes(block))


# ============================================================ AES-128-CCM（L=7, tag=8）

def _ccm_b0(nonce, length, tag_len, length_field):
    flags = ((tag_len - 2) // 2) << 3 | (length_field - 1)
    return bytes([flags]) + bytes(nonce) + int(length).to_bytes(length_field, "big")


def _ccm_ctr(round_keys, nonce, length_field, counter):
    prefix = bytes([length_field - 1]) + bytes(nonce)
    return _aes_encrypt_block(round_keys, prefix + int(counter).to_bytes(length_field, "big"))


def _xor(a, b):
    return bytes(bytearray(x ^ y for x, y in zip(a, b)))


def _ccm_seal(key, nonce, plaintext, tag_len=8, length_field=7):
    round_keys = _round_keys(key)
    mac = _aes_encrypt_block(round_keys, _ccm_b0(nonce, len(plaintext), tag_len, length_field))
    data = bytes(plaintext)
    padding = (-len(data)) % 16
    padded = data + b"\x00" * padding
    for offset in range(0, len(padded), 16):
        mac = _aes_encrypt_block(round_keys, _xor(padded[offset:offset + 16], mac))
    out = bytearray()
    for index in range(0, len(data), 16):
        stream = _ccm_ctr(round_keys, nonce, length_field, index // 16 + 1)
        out += _xor(data[index:index + 16], stream)
    s0 = _ccm_ctr(round_keys, nonce, length_field, 0)
    return bytes(out) + _xor(mac[:tag_len], s0[:tag_len])


def _ccm_open(key, nonce, ciphertext, tag, tag_len=8, length_field=7):
    round_keys = _round_keys(key)
    data = bytearray()
    for index in range(0, len(ciphertext), 16):
        stream = _ccm_ctr(round_keys, nonce, length_field, index // 16 + 1)
        data += _xor(ciphertext[index:index + 16], stream)
    mac = _aes_encrypt_block(round_keys, _ccm_b0(nonce, len(data), tag_len, length_field))
    padding = (-len(data)) % 16
    padded = bytes(data) + b"\x00" * padding
    for offset in range(0, len(padded), 16):
        mac = _aes_encrypt_block(round_keys, _xor(padded[offset:offset + 16], mac))
    s0 = _ccm_ctr(round_keys, nonce, length_field, 0)
    if _xor(mac[:tag_len], s0[:tag_len]) != bytes(tag):
        raise ValueError("ccm tag mismatch")
    return bytes(data)


def cipher_msg(key, plaintext):
    """nonce(8) || ciphertext || tag(8)，与 Go 的 CipherMsg 一致。"""
    nonce = _token_bytes(8)
    return nonce + _ccm_seal(key, nonce, plaintext)


def decipher_msg(key, blob):
    if len(blob) < 16:
        raise ValueError("cipher blob too short")
    return _ccm_open(key, blob[:8], blob[8:-8], blob[-8:])


# ============================================================ HKDF / P-256 ECDH

_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_A = _P - 3
_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
_GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def _powmod(base, exponent, modulus):
    """三参数 pow 的兜底实现：个别固件不带 pow(x, y, m)。"""
    result = 1
    base %= modulus
    while exponent:
        if exponent & 1:
            result = result * base % modulus
        base = base * base % modulus
        exponent >>= 1
    return result


def _inv(value, modulus):
    """模逆：不依赖 pow(x, -1, m)（MicroPython 不支持负指数）。"""
    return _powmod(value % modulus, modulus - 2, modulus)


def _ec_add(p1, p2):
    """仿射加法：仅供桌面自检对齐，正式路径走 Jacobian。"""
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    if p1[0] == p2[0]:
        if (p1[1] + p2[1]) % _P == 0:
            return None
        lam = (3 * p1[0] * p1[0] + _A) * _inv(2 * p1[1], _P) % _P
    else:
        lam = (p2[1] - p1[1]) * _inv(p2[0] - p1[0], _P) % _P
    x = (lam * lam - p1[0] - p2[0]) % _P
    return x, (lam * (p1[0] - x) - p1[1]) % _P


def _jac_double(point):
    if point is None:
        return None
    x1, y1, z1 = point
    if y1 == 0 or z1 == 0:
        return None
    delta = z1 * z1 % _P
    gamma = y1 * y1 % _P
    beta = x1 * gamma % _P
    alpha = 3 * (x1 - delta) * (x1 + delta) % _P
    x3 = (alpha * alpha - 8 * beta) % _P
    z3 = ((y1 + z1) * (y1 + z1) - gamma - delta) % _P
    y3 = (alpha * (4 * beta - x3) - 8 * gamma * gamma) % _P
    return (x3, y3, z3)


def _jac_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1, z1 = p1
    x2, y2, z2 = p2
    z1z1 = z1 * z1 % _P
    z2z2 = z2 * z2 % _P
    u1 = x1 * z2z2 % _P
    u2 = x2 * z1z1 % _P
    s1 = y1 * z2 * z2z2 % _P
    s2 = y2 * z1 * z1z1 % _P
    if u1 == u2:
        if s1 != s2:
            return None
        return _jac_double(p1)
    hh = (u2 - u1) % _P
    i = 4 * hh * hh % _P
    j = hh * i % _P
    r = 2 * (s2 - s1) % _P
    v = u1 * i % _P
    x3 = (r * r - j - 2 * v) % _P
    y3 = (r * (v - x3) - 2 * s1 * j) % _P
    z3 = ((z1 + z2) * (z1 + z2) - z1z1 - z2z2) % _P * hh % _P
    return (x3, y3, z3)


def _ec_mul(scalar, point):
    """Jacobian 坐标标量乘：只有最后一次求逆，ESP32-C3 上比逐次求逆快两个数量级。"""
    if point is None:
        return None
    scalar %= _N
    if scalar == 0:
        return None
    result = None
    addend = (point[0], point[1], 1)
    while scalar:
        if scalar & 1:
            result = _jac_add(result, addend)
        addend = _jac_double(addend)
        scalar >>= 1
    if result is None:
        return None
    x, y, z = result
    if z == 0:
        return None
    zinv = _inv(z, _P)
    zinv2 = zinv * zinv % _P
    return (x * zinv2 % _P, y * zinv2 * zinv % _P)


def create_keypair():
    """返回 (priv 32B, pub64 = X||Y)。"""
    while True:
        priv = _randbelow(_N - 1) + 1
        point = _ec_mul(priv, (_GX, _GY))
        if point is not None:
            return priv.to_bytes(32, "big"), point[0].to_bytes(32, "big") + point[1].to_bytes(32, "big")


def derive_session_key(my_pri, peer_pub64):
    peer = (int.from_bytes(peer_pub64[:32], "big"), int.from_bytes(peer_pub64[32:], "big"))
    shared = _ec_mul(int.from_bytes(my_pri, "big"), peer)
    if shared is None:
        raise ValueError("invalid shared point")
    return _sha256(shared[0].to_bytes(32, "big"))[:16]


# ============================================================ 三层帧

def _checksum_neg(data):
    return (-sum(data)) & 0xFF


def encode_conn(frame_type, body, seq):
    length = len(body) + 4
    if length > 255:
        raise ValueError("conn body too long")
    head = bytes([0xAA, 0x55, length, seq & 0xFF, frame_type]) + bytes(body)
    return head + bytes([_checksum_neg(head[2:])])


def decode_conn(buf):
    if len(buf) < 6 or buf[0] != 0xAA or buf[1] != 0x55:
        raise ValueError("conn sync mismatch")
    length = buf[2]
    body_len = length - 4
    if body_len < 0 or 5 + body_len > len(buf):
        raise ValueError("conn bad length")
    return buf[4], bytes(buf[5:5 + body_len]), buf[3]


def encode_security(cmd, body, seq):
    return bytes([cmd, seq & 0xFF, len(body)]) + bytes(body)


def decode_security(buf):
    if len(buf) < 3:
        raise ValueError("security frame too short")
    end = min(3 + buf[2], len(buf))
    return buf[0], bytes(buf[3:end]), buf[1]


def encode_biz(biz_type, body):
    length = len(body) + 4
    out = bytearray(length)
    out[0] = biz_type
    out[1] = length
    out[3:3 + len(body)] = body
    out[length - 1] = _checksum_neg(out[:length - 1])
    return bytes(out)


def decode_biz(buf):
    if len(buf) < 4:
        raise ValueError("biz frame too short")
    return bytes(buf[3:len(buf) - 1])


T1, T2, T3 = 0x01, 0x02, 0x03
C1, C2, C3, C4 = 0x01, 0x02, 0x03, 0x04
BIZ_TYPE_AC = 32


class Handshake:
    """握手状态机：出包构造 + 入包解析（对应 Go 的 proto.HandshakeState）。"""

    def __init__(self, advertis_data, open_id6):
        if len(advertis_data) < 11:
            raise ValueError("error")
        if len(open_id6) != 6:
            raise ValueError("error")
        self.advertis_data = bytes(advertis_data)
        self.open_id6 = bytes(open_id6)
        self.root_key = derive_root_key(self.advertis_data)
        self.session_key = None
        self.my_pri = None
        self.my_pub64 = None
        self.peer_pub64 = None
        self._conn_seq = _randbelow(254) + 1
        self._sec_seq = _randbelow(254) + 1

    def _next_conn(self):
        self._conn_seq = self._conn_seq % 255 + 1
        return self._conn_seq

    def _next_sec(self):
        self._sec_seq = self._sec_seq % 255 + 1
        return self._sec_seq

    def build_get_version(self):
        return encode_conn(T1, bytes([1, 0, 0, 0, 0, 0, 0, 0, 0, 0]), self._next_conn())

    def build_c1(self):
        return encode_conn(T2, cipher_msg(self.root_key, encode_security(C1, self.open_id6, self._next_sec())),
                           self._next_conn())

    def build_c2(self):
        return encode_conn(T2, cipher_msg(self.root_key, encode_security(C2, b"", self._next_sec())),
                           self._next_conn())

    def build_c3(self):
        if self.session_key is None:
            raise ValueError("error")
        inner = cipher_msg(self.session_key, self.advertis_data)
        body = self.my_pub64 + inner
        return encode_conn(T2, cipher_msg(self.root_key, encode_security(C3, body, self._next_sec())),
                           self._next_conn())

    def build_biz(self, biz_body):
        if self.session_key is None:
            raise ValueError("error")
        biz = encode_biz(BIZ_TYPE_AC, biz_body)
        return encode_conn(T3, cipher_msg(self.session_key, encode_security(C4, biz, self._next_sec())),
                           self._next_conn())

    def on_recv(self, raw):
        """返回 dict(kind, result, peer_pub64, biz_body)。"""
        frame_type, body, _seq = decode_conn(raw)
        info = {"kind": "unknown", "result": -1, "body": body}
        if frame_type == T1:
            info["kind"] = "t1"
            return info
        if frame_type in (T2, T3) and len(body) < 16:
            info["kind"] = "sec_error"
            return info
        if frame_type == T2:
            inner = decipher_msg(self.root_key, body)
        elif frame_type == T3:
            if self.session_key is None:
                raise ValueError("error")
            inner = decipher_msg(self.session_key, body)
        else:
            return info
        cmd, sec_body, _ = decode_security(inner)
        if cmd == C1:
            info["kind"] = "c1"
            info["result"] = sec_body[0] if sec_body else -1
        elif cmd == C2:
            info["kind"] = "c2"
            info["peer_pub64"] = sec_body
        elif cmd == C3:
            info["kind"] = "c3"
            info["result"] = sec_body[0] if sec_body else -1
        elif cmd == C4:
            info["kind"] = "biz"
            info["biz_body"] = decode_biz(sec_body)
        else:
            info["kind"] = "unknown_sec"
        return info


# ============================================================ 空调业务帧

MODE_AUTO, MODE_COOL, MODE_DRY, MODE_HEAT, MODE_FAN, MODE_SMART_DRY = 1, 2, 3, 4, 5, 6
WIND_LOW, WIND_MID, WIND_HIGH, WIND_FULL, WIND_AUTO = 40, 60, 80, 100, 102

MODE_NAMES = {MODE_AUTO: "auto", MODE_COOL: "cool", MODE_DRY: "dry",
              MODE_HEAT: "heat", MODE_FAN: "fan", MODE_SMART_DRY: "smart_dry"}
WIND_NAMES = {WIND_LOW: "low", WIND_MID: "mid", WIND_HIGH: "high",
              WIND_FULL: "full", WIND_AUTO: "auto"}
MODE_BY_NAME = {value: key for key, value in MODE_NAMES.items()}
WIND_BY_NAME = {value: key for key, value in WIND_NAMES.items()}

# 美居 app 功能开关：属性帧（0xB0）与 0x40 控制帧两套下发方式
PROP_FEATURES = {
    "against_cool": (0x42, 0x00),        # 防直吹，值 1/2
    "auto_against_cool": (0x26, 0x02),   # 自动防直吹，0/1
    "no_wind_sense": (0x18, 0x00),       # 无风感，0/1
    "prevent_super_cool": (0x49, 0x00),  # 防过冷，0/1（数据固定 5 字节）
    "self_clean": (0x39, 0x00),          # 自清洁，0/1
}

FRAME_FEATURES = {
    "sleep": "cosy_sleep_mode",      # 舒睡：frame[18] bit0-1
    "turbo": "strong",               # 强劲：frame[18] bit5
    "power_save": "power_save",      # 省电：frame[18] bit3
    "eco": "eco_func",               # 节能：frame[19] bit7
    "elec_heat": "elec_heat",        # 电辅热：frame[19] bit3
    "natural_wind": "natural_wind",  # 自然风：frame[27] bit6
    "buzzer": "btn_sound",           # 蜂鸣：frame[11] bit6
}

ANGLE_STEPS = (1, 25, 50, 75, 100)
ANGLE_QUERY_PROPS = ((0x79, 0x00), (0x7A, 0x00), (0x09, 0x00), (0x0A, 0x00))
FEATURE_QUERY_PROPS = ((0x42, 0x00), (0x18, 0x00), (0x26, 0x02), (0x39, 0x00),
                       (0x49, 0x00))
QUERY_PROPS = ANGLE_QUERY_PROPS + FEATURE_QUERY_PROPS

_CRC8854 = b"\x00\x5e\xbc\xe2\x61\x3f\xdd\x83\xc2\x9c\x7e\x20\xa3\xfd\x1f\x41\x9d\xc3\x21\x7f\xfc\xa2\x40\x1e\x5f\x01\xe3\xbd\x3e\x60\x82\xdc\x23\x7d\x9f\xc1\x42\x1c\xfe\xa0\xe1\xbf\x5d\x03\x80\xde\x3c\x62\xbe\xe0\x02\x5c\xdf\x81\x63\x3d\x7c\x22\xc0\x9e\x1d\x43\xa1\xff\x46\x18\xfa\xa4\x27\x79\x9b\xc5\x84\xda\x38\x66\xe5\xbb\x59\x07\xdb\x85\x67\x39\xba\xe4\x06\x58\x19\x47\xa5\xfb\x78\x26\xc4\x9a\x65\x3b\xd9\x87\x04\x5a\xb8\xe6\xa7\xf9\x1b\x45\xc6\x98\x7a\x24\xf8\xa6\x44\x1a\x99\xc7\x25\x7b\x3a\x64\x86\xd8\x5b\x05\xe7\xb9\x8c\xd2\x30\x6e\xed\xb3\x51\x0f\x4e\x10\xf2\xac\x2f\x71\x93\xcd\x11\x4f\xad\xf3\x70\x2e\xcc\x92\xd3\x8d\x6f\x31\xb2\xec\x0e\x50\xaf\xf1\x13\x4d\xce\x90\x72\x2c\x6d\x33\xd1\x8f\x0c\x52\xb0\xee\x32\x6c\x8e\xd0\x53\x0d\xef\xb1\xf0\xae\x4c\x12\x91\xcf\x2d\x73\xca\x94\x76\x28\xab\xf5\x17\x49\x08\x56\xb4\xea\x69\x37\xd5\x8b\x57\x09\xeb\xb5\x36\x68\x8a\xd4\x95\xcb\x29\x77\xf4\xaa\x48\x16\xe9\xb7\x55\x0b\x88\xd6\x34\x6a\x2b\x75\x97\xc9\x4a\x14\xf6\xa8\x74\x2a\xc8\x96\x15\x4b\xa9\xf7\xb6\xe8\x0a\x54\xd7\x89\x6b\x35"


def _make_sum(data, count):
    return (255 - sum(data[:count]) + 1) & 0xFF


def _crc8854(data, count):
    value = 0
    for index in range(count):
        value = _CRC8854[value ^ data[index]]
    return value


class ACState:
    """控制帧编码所需状态，默认值与 Go 的 NewACState 一致。"""

    def __init__(self):
        self.run_status = 0
        self.control_source = 1
        self.i_mode = 0
        self.child_sleep_mode = 0
        self.timing_type = 0
        self.quick_chk_sts = 0
        self.btn_sound = 1
        self.mode = MODE_COOL
        self.temp_set = 26.0
        self.temp_mode_switch = 0
        self.wind_speed = WIND_AUTO
        self.timing_is_valid = 0
        self.timing_on_switch = 0
        self.timing_off_switch = 0
        self.timing_on_minute = 0
        self.timing_off_minute = 0
        self.cosy_wind = 0
        self.left_up_down = 0
        self.right_up_down = 0
        self.left_left_right = 0
        self.right_left_right = 0
        self.cosy_sleep_mode = 0
        self.alm_sleep = 0
        self.power_save = 0
        self.farce_wind = 0
        self.strong = 0
        self.energy_save = 0
        self.body_sense = 0
        self.wisdom_eye = 0
        self.chg_of_air = 0
        self.diy_func = 0
        self.elec_heat = 0
        self.elec_heat_forced = 0
        self.clean_up_func = 0
        self.eco_func = 0
        self.sleep_func_state = 0
        self.tubro_func_state = 0
        self.against_cool = 0
        self.night_light = 0
        self.pmv = 0
        self.dust_flow = 0
        self.clean_fan_run_time = 0
        self.sleep_temps = [26.0] * 10
        self.comfort_sleep_time = 10
        self.natural_wind = 0
        self.temp_set2 = 26.0
        self.humidity = 0
        self.down_wind = 0
        self.cseco = 0
        self.order = 1


def _round_half(value):
    return int(value + 0.5) if value >= 0 else -int(-value + 0.5)


def _check_temp(value):
    temp = _round_half(value)
    return 17 if temp < 17 else (30 if temp > 30 else temp)


def build_control_frame(state):
    """控制帧：opcode 0x40，37 字节。"""
    frame = bytearray(37)
    frame[0] = 0xAA
    frame[2] = 0xAC
    frame[8] = 2
    frame[9] = 2
    frame[10] = 64
    state.control_source = 1
    frame[11] = (((state.btn_sound & 1) << 6) | ((state.quick_chk_sts & 1) << 5) |
                 ((state.timing_type & 1) << 4) | ((state.child_sleep_mode & 1) << 3) |
                 ((state.i_mode & 1) << 2) | ((state.control_source & 1) << 1) |
                 (state.run_status & 1))
    frame[12] = (state.mode & 7) << 5
    tenth = _round_half(10 * state.temp_set)
    if 160 <= tenth <= 300:
        frame[12] |= (tenth // 10 - 16) & 15
    if tenth % 10 == 5:
        frame[12] |= 16
    elif tenth % 10 != 0:
        raise ValueError("error")
    frame[13] = ((state.timing_is_valid & 1) << 7) | (state.wind_speed & 127)
    if state.timing_type == 1:
        frame[14] = (state.timing_on_switch << 7) | (state.timing_on_hour << 2) | (state.timing_on_minute // 15)
        frame[15] = (state.timing_off_switch << 7) | (state.timing_off_hour << 2) | (3 & state.timing_off_minute)
        frame[16] = ((state.timing_on_minute % 15) << 4) | (state.timing_off_minute % 15)
    else:
        # 相对分钟模式：14/15 字节 = 开关位 + (小时*4+步长)，步长 15 分钟一档；
        # 16 字节高/低半字节分别是“开/关”的分钟余数（15-余数，15 表示 0 分钟）。
        on_minutes = state.timing_on_minute if state.timing_on_switch == 1 else 0
        off_minutes = state.timing_off_minute if state.timing_off_switch == 1 else 0
        if on_minutes > 0:
            frame[14] = 128 | ((on_minutes // 15) & 127)
        else:
            frame[14] = 127
        if off_minutes > 0:
            frame[15] = 128 | ((off_minutes // 15) & 127)
        else:
            frame[15] = 127
        frame[16] = (((15 - on_minutes % 15) & 15) << 4) | ((15 - off_minutes % 15) & 15)
    if state.cosy_wind == 0:
        frame[17] = 48 | ((state.right_left_right & 1) << 0) | ((state.left_left_right & 1) << 1) \
            | ((state.right_up_down & 1) << 2) | ((state.left_up_down & 1) << 3)
    elif state.cosy_wind < 10:
        frame[17] = state.cosy_wind + 16
    else:
        frame[17] = state.cosy_wind + 22
    frame[18] = ((3 & state.cosy_sleep_mode) | (state.alm_sleep << 2) | (state.power_save << 3) |
                 (state.farce_wind << 4) | (state.strong << 5) | (state.energy_save << 6) |
                 (state.body_sense << 7))
    state.chg_comfort_sleep = 1 if state.cosy_sleep_mode > 0 else 0
    frame[19] = ((state.wisdom_eye << 0) | (state.chg_of_air << 1) | (state.diy_func << 2) |
                 (state.elec_heat << 3) | (state.elec_heat_forced << 4) | (state.clean_up_func << 5) |
                 (state.chg_comfort_sleep << 6) | (state.eco_func << 7))
    frame[20] = ((state.sleep_func_state << 0) | (state.tubro_func_state << 1) |
                 (state.temp_mode_switch << 2) | (state.against_cool << 3) |
                 (state.night_light << 4) | (state.pmv << 5) | (state.dust_flow << 6) |
                 (state.clean_fan_run_time << 7))
    for index in range(5):
        low = _check_temp(state.sleep_temps[index * 2]) - 17
        high = _check_temp(state.sleep_temps[index * 2 + 1]) - 17
        frame[21 + index] = low | (high << 4)
    frame[26] = 0
    for index in range(8):
        if _round_half(10 * state.sleep_temps[index]) % 10 == 5:
            frame[26] |= 1 << index
    frame[27] = 0
    if _round_half(10 * state.sleep_temps[8]) % 10 == 5:
        frame[27] |= 16
    if _round_half(10 * state.sleep_temps[9]) % 10 == 5:
        frame[27] |= 32
    frame[27] |= 15 & state.comfort_sleep_time
    frame[27] |= (8 & state.pmv) << 4
    frame[27] |= (1 & state.natural_wind) << 6
    frame[28] = (7 & state.pmv) << 5
    tenth2 = _round_half(10 * state.temp_set2 + 0.5)
    frame[28] |= (tenth2 // 10 - 12) & 31
    frame[29] = (127 & state.humidity) + 128
    frame[30] = (1 & state.down_wind) << 7
    frame[31] = 0
    frame[32] = state.cseco & 0xFF
    frame[33] = 0
    frame[34] = state.order & 0xFF
    frame[35] = _crc8854(frame[10:], 25)
    frame[1] = 36
    frame[36] = _make_sum(frame[1:], 35)
    return bytes(frame)


def build_query_frame(order, sound=0):
    """查询帧：opcode 0x41，24 字节。"""
    frame = bytearray(24)
    frame[0] = 0xAA
    frame[1] = 23
    frame[2] = 0xAC
    frame[8] = 0
    frame[9] = 3
    frame[10] = 65
    frame[11] = ((sound & 1) << 6) | 33
    frame[12] = 0
    frame[13] = 255
    frame[14] = 3
    frame[15] = 255
    frame[16] = 0
    frame[17] = 2
    frame[18] = 0
    frame[19] = 0
    frame[20] = 0
    frame[21] = order & 0xFF
    frame[22] = _crc8854(frame[10:], 12)
    frame[23] = _make_sum(frame[1:], 22)
    return bytes(frame)


def parse_status_frame(frame):
    """解析 0xC0 状态回包（对应 Go 的 ParseStatusFrame）。"""
    if not frame or frame[0] != 0xAA:
        raise ValueError("not an appliance frame")
    total = frame[1] + 1
    if _make_sum(frame[1:], total - 1) != 0:
        raise ValueError("checksum fail")
    if frame[10] != 0xC0:
        raise ValueError("error")
    body = frame[10:]

    def at(index):
        """越界读 0：设备回了短帧也不能抛异常。"""
        return body[index] if index < len(body) else 0

    status = {"raw": _hex(frame)}
    status["fault"] = 1 if 128 & at(1) else 0
    status["power"] = 1 if 1 & at(1) else 0
    status["mode"] = (224 & at(2)) >> 5
    status["mode_name"] = MODE_NAMES.get(status["mode"], str(status["mode"]))
    temp = float(16 + (15 & at(2)))
    if 16 & at(2):
        temp += 0.5
    status["temp_set"] = temp
    status["wind_speed"] = at(3)
    status["wind_name"] = WIND_NAMES.get(at(3), str(at(3)))
    status["swing_lr"] = 0
    status["swing_ud"] = 0
    status["wind_lr"] = 0
    status["wind_ud"] = 0
    if (240 & at(7)) == 48:
        # S[7] 低 4 位：bit0-1 左右导风板代码，bit2-3 上下导风板代码，3=摆动
        status["wind_lr"] = at(7) & 0x03
        status["wind_ud"] = (at(7) >> 2) & 0x03
        status["swing_lr"] = 1 if status["wind_lr"] else 0
        status["swing_ud"] = 1 if status["wind_ud"] else 0
    status["strong"] = 1 if 32 & at(8) else 0
    status["elec_heat"] = 1 if 8 & at(9) else 0
    status["eco"] = 1 if 16 & at(9) else 0
    status["sleep"] = at(8) & 0x03
    status["power_save"] = 1 if 8 & at(8) else 0
    status["natural_wind"] = 1 if 2 & at(9) else 0
    status["comfort_sleep"] = 1 if 64 & at(9) else 0
    status["against_cool"] = 1 if 32 & at(10) else 0
    # 室内/室外温度：S[11]/S[12] 为偏移后的半度值，S[15] 为小数位；无效值给 None
    status["temp_in"] = None
    status["temp_out"] = None
    if 30 <= at(11) <= 130:
        tin = float(int((at(11) - 50) / 2))
        tin = tin - 0.1 * (at(15) & 15) if tin < 0 else tin + 0.1 * (at(15) & 15)
        status["temp_in"] = round(tin, 1)
    if 30 <= at(12) <= 130:
        tout = (at(12) - 50) / 2.0 + 0.1 * ((at(15) >> 4) & 15)
        status["temp_out"] = round(tout, 1)
    status["temp_set2"] = float(12 + (31 & at(13)))
    if 16 & at(2):
        status["temp_set2"] += 0.5
    status["screen"] = (112 & at(14)) >> 4
    status["err_code"] = at(16)
    return status


# ============================================================ 属性帧 / 角度 / 屏显

def build_property_frame(blocks, order=1):
    """0xB0 属性控制帧：只带指定属性块。"""
    body = bytearray()
    body.append(0xB0)
    body.append(len(blocks) & 0xFF)
    for block in blocks:
        body.extend(bytearray(block))
    body.append(order & 0xFF)
    body.append(_crc8854(body, len(body)))
    total = len(body) + 12
    frame = bytearray(total)
    frame[0] = 0xAA
    frame[1] = len(body) + 11
    frame[2] = 0xAC
    frame[8] = 2
    frame[9] = 2
    frame[10:10 + len(body)] = body
    frame[total - 1] = _make_sum(frame[1:], total - 2)
    return bytes(frame)


def snap_angle(value):
    try:
        number = int(value or 0)
    except Exception:
        number = 0
    best = ANGLE_STEPS[0]
    best_dist = abs(best - number)
    for step in ANGLE_STEPS:
        dist = abs(step - number)
        if dist < best_dist:
            best = step
            best_dist = dist
    return best


def build_angle_payload(kind, value=0, order=1):
    block_id = 0x0A if str(kind or "").lower() == "lr" else 0x09
    block = [block_id, 0x00, 0x01, snap_angle(value)]
    return build_property_frame([block], order)


def build_prop_payload(ident, sub, value, order=1):
    ident = int(ident) & 0xFF
    if ident == 0x49:
        data = [int(value) & 0xFF, 0xFF, 0xFF, 0xFF, 0xFF]
    else:
        data = [int(value) & 0xFF]
    block = [ident, int(sub) & 0xFF, len(data)] + data
    return build_property_frame([block], order)


def build_property_query(props=None, order=None):
    """0xB1 属性查询帧：一次只带一个属性（多属性设备不回包）。"""
    props = list(ANGLE_QUERY_PROPS if props is None else props)
    if order is None:
        order = _randbelow(254) + 1
    body = bytearray()
    body.append(0xB1)
    body.append(len(props) & 0xFF)
    for ident, sub in props:
        body.append(int(ident) & 0xFF)
        body.append(int(sub) & 0xFF)
    body.append(int(order) & 0xFF)
    body.append(_crc8854(body, len(body)))
    total = len(body) + 12
    frame = bytearray(total)
    frame[0] = 0xAA
    frame[1] = len(body) + 11
    frame[2] = 0xAC
    frame[8] = 2
    frame[9] = 3
    frame[10:10 + len(body)] = body
    frame[total - 1] = _make_sum(frame[1:], total - 2)
    return bytes(frame)


def parse_property_reply(frame):
    """解析 0xB1 回包里的固定风向角度。"""
    angles = {}
    body = frame[10:] if len(frame) > 10 else b""
    if len(body) < 4 or body[0] != 0xB1:
        return angles
    count = body[1]
    cursor = 2
    for _ in range(count):
        if cursor + 4 > len(body):
            break
        ident = body[cursor]
        sub = body[cursor + 1]
        length = (body[cursor + 2] << 8) | body[cursor + 3]
        data = body[cursor + 4:cursor + 4 + length]
        cursor += 4 + length
        if sub != 0:
            continue
        if not data:
            if ident in (0x79, 0x7A):
                key = "ud" if ident == 0x79 else "lr"
                angles.setdefault(key, {})["range_missing"] = True
            continue
        if ident in (0x79, 0x7A) and length >= 3:
            key = "ud" if ident == 0x79 else "lr"
            angles.setdefault(key, {}).update({
                "up": int(data[0]), "down": int(data[1]), "remember": int(data[2])})
        elif ident in (0x09, 0x0A):
            key = "ud" if ident == 0x09 else "lr"
            angles.setdefault(key, {})["cur"] = int(data[0])
    return angles


def parse_property_values(frame):
    """解析 0xB1 回包里的所有属性块，返回 {(id, sub): [data...]}。"""
    values = {}
    body = frame[10:] if len(frame) > 10 else b""
    if len(body) < 4 or body[0] != 0xB1:
        return values
    count = body[1]
    cursor = 2
    for _ in range(count):
        if cursor + 4 > len(body):
            break
        ident = body[cursor]
        sub = body[cursor + 1]
        length = (body[cursor + 2] << 8) | body[cursor + 3]
        data = body[cursor + 4:cursor + 4 + length]
        cursor += 4 + length
        values[(ident, sub)] = list(data)
    return values


def parse_angle_blocks(frame):
    """从业务帧里扫角度属性块（0x79/0x7A 范围、0x09/0x0A 当前角度）。"""
    angles = {}
    body = frame[10:] if len(frame) > 10 else b""
    for block_id, key in ((0x79, "ud"), (0x7A, "lr")):
        for index in range(2, max(2, len(body) - 5)):
            if body[index] != block_id or body[index + 1] != 0 or body[index + 2] != 3:
                continue
            angles.setdefault(key, {})
            angles[key].update({"up": int(body[index + 3]), "down": int(body[index + 4]),
                                "remember": int(body[index + 5])})
            break
    for block_id, key in ((0x09, "ud"), (0x0A, "lr")):
        for index in range(2, max(2, len(body) - 3)):
            if body[index] != block_id or body[index + 1] != 0 or body[index + 2] != 1:
                continue
            angles.setdefault(key, {})
            angles[key]["cur"] = int(body[index + 3])
            break
    return angles


def build_screen_toggle(order=1, buzzer_on=True):
    """屏显（LED）切换帧，36 字节。设备只认切换，需回读 0xC0 的 screen 判断。"""
    body = bytearray(25)
    body[0] = 0x41
    body[1] = 0xC1 if buzzer_on else 0x81
    body[3] = 0xFF
    body[4] = 0x02
    body[5] = 0xFF
    body[6] = 0x02
    body[7] = 0x02
    body[23] = int(order or 1) & 0xFF
    body[24] = _crc8854(body, 23)
    frame = bytearray(36)
    frame[0] = 0xAA
    frame[1] = 35
    frame[2] = 0xAC
    frame[8] = 0
    frame[9] = 3
    frame[10:35] = body
    frame[35] = _make_sum(frame[1:], 34)
    return bytes(frame)


# ============================================================ BLE 传输层（MicroPython）

try:
    import bluetooth
except Exception:      # 固件不带 BLE 时模块仍可 import，只降级
    bluetooth = None

_MIDEA_COMPANY_ID = 0x06A8
_UUID_SVC = 0xFFA0
_UUID_WRITE = 0xFFA1
_UUID_NOTIFY = 0xFFA2
_UUID_CCCD = 0x2902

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


def _uuid_eq(uuid, value):
    """GATT 事件里的 uuid 可能是 UUID/int/bytes，这里统一比较。"""
    try:
        value = int(value)
        if isinstance(uuid, int):
            return uuid == value
        if isinstance(uuid, (bytes, bytearray)):
            raw = bytes(uuid)
            if len(raw) == 2:
                return (raw[0] | (raw[1] << 8)) == value
            return False
        short = "%02x%02x" % ((value >> 8) & 0xFF, value & 0xFF)
        return short in str(uuid).lower()
    except Exception:
        return False


def _format_addr(addr):
    """esp32 扫描结果的 addr 已是与 Android 一致的大端字节序。"""
    return ":".join("%02X" % item for item in bytes(addr))


def _longest_manufacturer(raw, company_id):
    """从原始 AD 数据里取指定厂商的最长负载（与 APK 的解析等价）。"""
    if not raw:
        return None
    longest = None
    position = 0
    size = len(raw)
    while position + 1 < size:
        length = raw[position]
        if length == 0 or position + length >= size:
            break
        if raw[position + 1] == 0xFF and length >= 3 and position + 4 <= size:
            ident = raw[position + 2] | (raw[position + 3] << 8)
            if ident == company_id:
                end = min(position + 1 + length, size)
                payload = bytes(raw[position + 4:end])
                if longest is None or len(payload) > len(longest):
                    longest = payload
        position += length + 1
    return longest


def _build_advertis_data(payload, addr):
    """0xAC + SN8 + MAC6，MAC 优先取负载尾部，否则用扫描到的地址补齐。"""
    if not payload or len(payload) < 9 or payload[0] != 0x01:
        return None
    result = bytearray(15)
    result[0] = 0xAC
    result[1:9] = payload[1:9]
    if len(payload) >= 25:
        for index in range(6):
            result[9 + index] = payload[24 - index]
        return bytes(result)
    if addr is None or len(addr) != 6:
        return None
    for index in range(6):
        result[9 + index] = addr[index]
    return bytes(result)


class BleLink:
    """扫描 + GATT 连接：代替手机端的 Java 桥，事件全部经 IRQ 回调进引擎队列。"""

    def __init__(self, engine):
        self.engine = engine
        self.devices = {}
        self.ready = False
        self.scanning = False
        self.closed = False
        self.ble = None
        self.conn = None
        self.mtu = 23
        self.write_handle = None
        self.notify_handle = None
        self.cccd_handle = None
        self._cccd_pending = False
        self._svc_start = None
        self._svc_end = None
        self._write_end = None
        self._txq = []
        self._tx = None
        self._tx_off = 0
        self._inflight = False
        self._scan_deadline = 0.0
        self._scan_publish = 0.0
        self._failed = 0
        self._dirty = False

    # ---------------- 初始化
    def _ensure_ble(self):
        if self.ble is not None:
            return self.ble
        if bluetooth is None:
            self.engine.set_error("error")
            return None
        # 说明：BLE 控制器要一块 ~32KB 连续内部内存，必须早于 WiFi/mdot 初始化
        # （否则 BLE assert emi.c 164 直接硬复位）。boot.py 里已经先调用了
        # prepare()，这里只是兜底。
        try:
            gc.collect()
        except Exception:
            pass
        try:
            ble = bluetooth.BLE()
            # boot.py 可能已经裸起过 BLE 栈：已经 active 就不要再 init 一次
            if not ble.active():
                ble.active(True)
            # 不主动要 247 的 MTU：C3 上 BLE 缓冲区也是抢内存的大户，默认 23 够用
            # （写帧按 mtu-3 分片，20 字节一片）。
            ble.irq(self._irq)
            self.ble = ble
        except Exception as error:
            _log("ble init", error)
            self.engine.set_error(str(error))
            return None
        finally:
            pass
        return self.ble

    # ---------------- 扫描
    def start_scan(self, seconds=None):
        ble = self._ensure_ble()
        if ble is None:
            return False
        duration = float(seconds or _SCAN_SECONDS)
        self.stop_scan()
        self.devices.clear()
        self.engine.set_devices(self.device_list())
        self.engine.set_scanning(True)
        try:
            # 用有限时长（到点硬件自己停），stop_scan 只是提前收手，别指望 gap_scan(None)
            ble.gap_scan(int(duration * 1000), 30000, 30000, True)
        except Exception as error:
            _log("gap_scan", error)
            self.engine.set_scanning(False)
            self.engine.set_error(str(error))
            return False
        self.scanning = True
        self.closed = False
        self._scan_deadline = time.time() + duration
        self._scan_publish = 0.0
        self.engine.set_scan_left(duration)
        return True

    def stop_scan(self):
        was = self.scanning
        self.scanning = False
        self._scan_deadline = 0.0
        self.engine.set_scanning(False)
        self.engine.set_scan_left(0)
        if was and self.ble is not None:
            try:
                self.ble.gap_scan(None)
            except Exception as error:
                _log("stop scan", error)

    def _scan_tick(self):
        """扫描倒计时：每 0.5 秒把剩余秒数推到状态里，到点自动停止。"""
        if not self.scanning:
            return
        now = time.time()
        left = self._scan_deadline - now
        if left <= 0:
            self.stop_scan()
            return
        if now - self._scan_publish >= 0.5:
            self._scan_publish = now
            self.engine.set_scan_left(int(left + 0.999))

    def _on_scan_result(self, data):
        try:
            addr_type, addr, _adv_type, rssi, adv = data[0], data[1], data[2], data[3], data[4]
            raw = bytes(adv)
            payload = _longest_manufacturer(raw, _MIDEA_COMPANY_ID)
            if not payload or payload[0] != 0x01:
                return
            address = _format_addr(addr)
            previous = self.devices.get(address)
            if previous is not None and len(previous["payload"]) >= len(payload):
                return
            advertis = _build_advertis_data(payload, bytes(addr))
            self.devices[address] = {
                "address": address,
                "name": "",
                "rssi": int(rssi),
                "payload": payload,
                "advertisData": advertis,
                "addr_type": addr_type,
                "addr": bytes(addr),
            }
            # 中断里不做排序/建列表/读配置：只打脏标记，真正的推送交给 tick
            self._dirty = True
        except Exception as error:
            _log("scan parse", error)

    def device_list(self):
        items = list(self.devices.values())
        try:
            items = sorted(items, key=lambda item: -item["rssi"])
        except Exception:
            pass
        return [{"address": item["address"], "name": item["name"], "rssi": item["rssi"],
                 "payload_len": len(item["payload"]),
                 "handshakable": item["advertisData"] is not None} for item in items]

    # ---------------- 连接
    def connect(self, address):
        item = self.devices.get(address)
        if item is None:
            self.engine.set_error("unknown")
            return False
        if item["advertisData"] is None:
            self.engine.set_error("error")
            return False
        ble = self._ensure_ble()
        if ble is None:
            return False
        self.stop_scan()
        self.close_link()
        self.ready = False
        self.closed = False
        self.write_handle = None
        self.notify_handle = None
        self.cccd_handle = None
        self._cccd_pending = False
        self._svc_start = None
        self._svc_end = None
        self.mtu = 23
        self._txq = []
        self._tx = None
        self._tx_off = 0
        self._inflight = False
        self.engine.begin_handshake(item)
        try:
            ble.gap_connect(item["addr_type"], item["addr"])
        except Exception as error:
            _log("gap_connect", error)
            self.engine.set_error(str(error))
            return False
        return True

    def close_link(self):
        """只断 GATT 连接（保留 BLE 栈），对应手机桥的 close()。"""
        if self.conn is not None and self.ble is not None:
            try:
                self.ble.gap_disconnect(self.conn)
            except Exception as error:
                _log("gap_disconnect", error)
        self.conn = None
        self.ready = False
        self.write_handle = None
        self.notify_handle = None
        self.cccd_handle = None
        self._cccd_pending = False
        self._txq = []
        self._tx = None
        self._tx_off = 0
        self._inflight = False

    def close(self):
        self.ready = False
        self.closed = True
        self.stop_scan()
        self.close_link()

    # ---------------- IRQ
    def _irq(self, event, data):
        try:
            if event == _IRQ_SCAN_RESULT:
                self._on_scan_result(data)
            elif event == _IRQ_SCAN_DONE:
                self.scanning = False
                self.engine.set_scanning(False)
                self.engine.set_scan_left(0)
            elif event == _IRQ_PERIPHERAL_CONNECT:
                self.conn = data[0]
                self._svc_start = None
                self._svc_end = None
                self.write_handle = None
                self.notify_handle = None
                self.cccd_handle = None
                self._cccd_pending = False
                try:
                    self.ble.gattc_exchange_mtu(self.conn)
                except Exception as error:
                    _log("exchange mtu", error)
                self.ble.gattc_discover_services(self.conn)
            elif event == _IRQ_PERIPHERAL_DISCONNECT:
                reason = data[1] if len(data) > 1 else None
                self.conn = None
                self.ready = False
                self.write_handle = None
                self.notify_handle = None
                self.cccd_handle = None
                self._cccd_pending = False
                self._inflight = False
                self._tx = None
                self._txq = []
                self.engine.link_down(reason if reason is not None else "not connected")
            elif event == _IRQ_MTU_EXCHANGED:
                self.mtu = int(data[1])
            elif event == _IRQ_GATTC_SERVICE_RESULT:
                if _uuid_eq(data[3], _UUID_SVC):
                    self._svc_start = data[1]
                    self._svc_end = data[2]
            elif event == _IRQ_GATTC_SERVICE_DONE:
                if self._svc_start is None:
                    self.engine.set_error("error")
                    self.close_link()
                    self.engine.link_down("error")
                else:
                    self.ble.gattc_discover_characteristics(self.conn, self._svc_start, self._svc_end)
            elif event == _IRQ_GATTC_CHARACTERISTIC_RESULT:
                handle = data[2]
                uuid = data[4]
                if _uuid_eq(uuid, _UUID_WRITE):
                    self.write_handle = handle
                elif _uuid_eq(uuid, _UUID_NOTIFY):
                    self.notify_handle = handle
            elif event == _IRQ_GATTC_CHARACTERISTIC_DONE:
                if self.write_handle is None or self.notify_handle is None:
                    self.engine.set_error("error")
                    self.close_link()
                    self.engine.link_down("error")
                else:
                    end = self._svc_end if self._svc_end else self.notify_handle + 4
                    self.ble.gattc_discover_descriptors(self.conn, self.notify_handle, end)
            elif event == _IRQ_GATTC_DESCRIPTOR_RESULT:
                handle = data[1]
                if self.cccd_handle is None and _uuid_eq(data[2], _UUID_CCCD):
                    self.cccd_handle = handle
            elif event == _IRQ_GATTC_DESCRIPTOR_DONE:
                if self.cccd_handle is None:
                    self.engine.set_error("error")
                    self.close_link()
                    self.engine.link_down("error")
                else:
                    self._cccd_pending = True
            elif event == _IRQ_GATTC_WRITE_DONE:
                handle, status = data[1], data[2]
                if handle == self.cccd_handle and self.cccd_handle is not None:
                    if status == 0:
                        self.ready = True
                        self.engine.link_ready()
                    else:
                        self.engine.set_error("error")
                        self.close_link()
                        self.engine.link_down("error")
                    return
                self._inflight = False
                if status != 0:
                    self._failed += 1
                    if self._failed >= 4:
                        self.engine.set_error("error")
                        self.close_link()
                        self.engine.link_down("error")
                    return
                self._failed = 0
                self._tx_off += self._chunk_size()
                if self._tx is not None and self._tx_off >= len(self._tx):
                    self._tx = None
                    self._tx_off = 0
            elif event == _IRQ_GATTC_NOTIFY or event == _IRQ_GATTC_INDICATE:
                self.engine.feed(bytes(data[2]))
        except Exception as error:
            self.engine._state["error"] = str(error)
            _log("ble irq %s" % event, error)

    # ---------------- 写入
    def _chunk_size(self):
        size = self.mtu - 3
        return size if size >= 20 else 20

    def write(self, data):
        if not self.ready or self.conn is None or self.write_handle is None:
            return False
        if len(self._txq) >= 8:
            return False
        self._txq.append(bytes(data))
        return True

    def _pump(self):
        if not self.ready or self.conn is None or self.write_handle is None:
            return
        if self._inflight:
            return
        if self._tx is None:
            if not self._txq:
                return
            self._tx = self._txq.pop(0)
            self._tx_off = 0
        chunk = self._tx[self._tx_off:self._tx_off + self._chunk_size()]
        if not chunk:
            self._tx = None
            self._tx_off = 0
            return
        try:
            self.ble.gattc_write(self.conn, self.write_handle, chunk, 1)
            self._inflight = True
        except Exception as error:
            _log("gattc_write", error)
            self._inflight = False
            self._tx = None
            self._tx_off = 0
            self.engine.set_error(str(error))
            self.engine.link_down(str(error))

    def tick(self):
        self._scan_tick()
        if self._dirty:
            self._dirty = False
            self.engine.set_devices(self.device_list())
        if self._cccd_pending is True and self.conn is not None and self.cccd_handle is not None:
            self._cccd_pending = False
            try:
                # Midea 的 FFA2 是 indicate 特征，CCCD 必须写 0x0002
                self.ble.gattc_write(self.conn, self.cccd_handle, b"\x02\x00", 1)
            except Exception as error:
                self.engine.set_error(str(error))
                self.engine.link_down(str(error))
        self._pump()


# ============================================================ 自动连接配置

# ============================================================ 协议引擎（同步驱动）

class Engine:
    """持有 BLE 链路与握手状态，串行执行握手/查询/控制。"""

    def __init__(self):
        self.queue = None
        self.running = False
        self.ble = None

        self.phase = ""
        self.hs = None
        self.advertis_data = None
        self.open_id6 = None
        self.order = 0
        self.ac = ACState()
        self.status = None
        self.op = None
        self.error = None
        self.log = ""
        self.logs = []
        self.done_count = 0
        self.error_seq = 0
        self.devices = []
        self.scanning = False
        self.scan_left = 0
        self._recv = b""
        self._next_send = 0.0
        self._tries = 0
        self._deadline = 0.0
        self._angle_due = 0.0
        self._angle_props = []
        self._state = {
            "connection": "idle",             # idle / connecting / connected
            "address": "",
            "device": "",
            "power": False,
            "mode": "cool",
            "temperature": 26.0,
            "fan": "auto",
            "up_down": False,
            "left_right": False,
            "wind_ud": 0,
            "wind_lr": 0,
            "indoor": None,
            "outdoor": None,
            "error": None,
            "timing": {"kind": "", "minutes": 0},
            "angle_ud": {"up": None, "down": None, "remember": None},
            "angle_lr": {"up": None, "down": None, "remember": None},
            "sleep": 0,
            "turbo": False,
            "eco": False,
            "elec_heat": False,
            "natural_wind": False,
            "power_save": False,
            "against_cool": False,
            "buzzer": True,
            "screen": None,
            "props": {},
        }

    # ---------------- 生命周期
    def start(self):
        """建好事件队列与 BLE 链路对象（不启动后台任务，纯同步）。"""
        if self.running:
            return True
        try:
            self.queue = []
            if self.ble is None:
                self.ble = BleLink(self)
            self.running = True
        except Exception as error:
            self.running = False
            self.set_error(str(error))
            return False
        return True

    def stop(self):
        self.running = False
        if self.ble is not None:
            try:
                self.ble.stop_scan()
                self.ble.close()
            except Exception as error:
                _log("stop scan", error)
        self.put(("stop", None))

    def put(self, event):
        if self.queue is None:
            return
        try:
            if len(self.queue) > 256:
                del self.queue[:64]
            self.queue.append(event)
        except Exception as error:
            _log("queue put", error)

    # ---------------- 状态
    def snapshot(self):
        data = dict(self._state)
        data["log"] = self.log
        data["logs"] = list(self.logs)
        data["scanning"] = self.scanning
        data["scan_left"] = self.scan_left
        data["devices"] = list(self.devices)
        return data

    def note(self, message):
        self.log = "%s %s" % (_stamp(), message)
        try:
            self.logs.append(self.log)
            if len(self.logs) > 10:
                del self.logs[:5]
        except Exception:
            pass
        _trace(message)

    def set_error(self, message):
        self._state["error"] = str(message)
        self.error_seq += 1
        self.note("error")

    def set_timing(self, kind, minutes):
        self._state["timing"] = {"kind": str(kind or ""), "minutes": int(minutes or 0)}

    def set_local(self, key, value):
        self._state[key] = value

    def set_scanning(self, flag):
        self.scanning = bool(flag)

    def set_scan_left(self, seconds):
        self.scan_left = int(seconds or 0)

    def set_devices(self, devices):
        self.devices = list(devices)

    def begin_handshake(self, item):
        self.phase = ""
        self.hs = None
        self.advertis_data = item["advertisData"]
        self.open_id6 = _token_bytes(6)
        self.ac = ACState()
        self.status = None
        self.op = None
        self._recv = b""
        self._state.update({"connection": "connecting", "address": item["address"],
                            "device": item.get("name") or item["address"], "error": None,
                            "timing": {"kind": "", "minutes": 0}})

    def link_ready(self):
        self.put(("ready", None))

    def link_down(self, reason):
        self.put(("down", reason))

    def feed(self, payload):
        self.put(("bytes", payload))

    # ---------------- 主循环（同步：谁调用谁推进）
    def pump(self):
        """排空 IRQ 事件队列 + 扫描倒计时 + 写队列 + 定时重发。"""
        count = 0
        while self.queue and count < 64:
            count += 1
            try:
                event = self.queue.pop(0)
            except Exception as error:
                _log("queue pop", error)
                break
            try:
                self._handle(event)
            except Exception as error:
                _log("engine event", error)
        try:
            self._tick()
        except Exception as error:
            _log("engine tick", error)

    def wait(self, timeout, condition=None, step=0.03):
        """阻塞推进引擎直到条件成立或超时；condition 为空表示“就等这么久”。"""
        self.start()
        deadline = _now() + float(timeout or 0.0)
        delay = int(step * 1000)
        while True:
            self.pump()
            if condition is not None:
                try:
                    if condition(self):
                        return True
                except Exception as error:
                    _log("wait condition", error)
            remaining = deadline - _now()
            if remaining <= 0:
                break
            try:
                time.sleep_ms(delay if remaining * 1000 > delay else int(remaining * 1000) + 1)
            except Exception:
                time.sleep(step)
        self.pump()
        return True if condition is None else bool(condition(self))

    def _handle(self, event):
        kind, payload = event
        if kind == "stop":
            if self.ble is not None:
                self.ble.close()
            self.phase = ""
            self._state["connection"] = "idle"
            return
        if kind == "ready":
            self._start_handshake()
            return
        if kind == "down":
            self.phase = ""
            self.op = None
            self._state["connection"] = "idle"
            if payload:
                self._state["error"] = str(payload)
            self.note("disconnect")
            return
        if kind == "bytes":
            self._recv += payload
            self._split_frames()
            return
        if kind == "connect":
            if self.ble is None or not self.ble.connect(payload):
                if self._state["connection"] == "connecting":
                    self._state["connection"] = "idle"
            return
        if kind == "disconnect":
            if self.ble is not None:
                self.ble.stop_scan()
                self.ble.close()
            self.phase = ""
            self.op = None
            self._state["connection"] = "idle"
            self.note("disconnect")
            return
        if kind == "op":
            self._start_op(payload)
            return

    def _start_handshake(self):
        if self.advertis_data is None:
            return
        try:
            self.hs = Handshake(self.advertis_data, self.open_id6)
        except Exception as error:
            self.set_error(str(error))
            return
        self.phase = "c1"
        self._tries = 0
        self._next_send = _now() + 0.3
        self._deadline = _now() + 30.0

    def _split_frames(self):
        frames = []
        buf = self._recv
        while True:
            index = -1
            for pos in range(0, max(0, len(buf) - 1)):
                if buf[pos] == 0xAA and buf[pos + 1] == 0x55:
                    index = pos
                    break
            if index < 0:
                buf = b""
                break
            if index > 0:
                buf = buf[index:]
            if len(buf) < 3:
                break
            total = 2 + buf[2]
            if len(buf) < total:
                break
            frames.append(buf[:total])
            buf = buf[total:]
        self._recv = buf
        for frame in frames:
            self._on_frame(frame)

    def _on_frame(self, frame):
        hs = self.hs
        phase = self.phase
        if hs is None:
            return
        try:
            info = hs.on_recv(frame)
        except Exception as error:
            _log("frame decode", error)
            return
        kind = info["kind"]
        if kind == "c1":
            if phase != "c1":
                return
            if info["result"] == 1:
                self._enter_biz()
            else:
                self.phase = "c2"
                self._tries = 0
                self._next_send = _now()
                self._c2_frame = hs.build_c2()
        elif kind == "c2":
            if phase != "c2":
                return
            peer = info.get("peer_pub64") or b""
            if len(peer) != 64:
                return
            try:
                private, public = create_keypair()
                session_key = derive_session_key(private, peer)
            except Exception as error:
                self.set_error(str(error))
                return
            hs.peer_pub64 = peer
            hs.my_pri, hs.my_pub64 = private, public
            hs.session_key = session_key
            self.phase = "c3"
            self._tries = 0
            self._next_send = _now()
            self._c3_frame = hs.build_c3()
        elif kind == "c3":
            if phase != "c3":
                return
            if info["result"] == 1:
                self._enter_biz()
            else:
                self.set_error("error")
                self.phase = ""
                self._state["connection"] = "idle"
        elif kind == "biz":
            body = info.get("biz_body") or b""
            angles = {}
            try:
                angles = parse_property_reply(body) or parse_angle_blocks(body)
            except Exception as error:
                _log("parse angle", error)
            props = {}
            try:
                props = parse_property_values(body)
            except Exception as error:
                _log("parse props", error)
            if props:
                self._apply_props(props)
            if angles:
                self._apply_angle(angles)
            status = None
            try:
                status = parse_status_frame(body)
            except Exception as error:
                if not angles and not props:
                    _log("parse status", error)
                    return
            if status is not None:
                self._apply_status(status)
            op = self.op
            if op is not None and len(body) > 10 and body[10] == 0xC0:
                self.op = None
                self.done_count += 1
                self.note("ok")
        elif kind == "sec_error":
            self.note("error")

    def _enter_biz(self):
        self.phase = "biz"
        self._state["connection"] = "connected"
        self.op = None
        self.note("connected")
        # 0xC0 状态帧不含角度/属性，握手后逐个发 0xB1 查询（失败只降级）
        self.queue_angle_query(2.0)
        self._start_op({"kind": "query", "label": "query"})

    def _apply_status(self, status):
        mode_name = status.get("mode_name") or "cool"
        wind_name = status.get("wind_name") or "auto"
        self.status = status
        self.ac.run_status = int(status.get("power") or 0)
        self.ac.mode = int(status.get("mode") or MODE_COOL)
        self.ac.temp_set = float(status.get("temp_set") or 26.0)
        if float(status.get("temp_set2") or 0) > 0:
            self.ac.temp_set2 = float(status["temp_set2"])
        self.ac.wind_speed = int(status.get("wind_speed") or WIND_AUTO)
        self.ac.eco_func = int(status.get("eco") or 0)
        self.ac.strong = int(status.get("strong") or 0)
        self.ac.elec_heat = int(status.get("elec_heat") or 0)
        self.ac.cosy_sleep_mode = int(status.get("sleep") or 0) & 3
        self.ac.natural_wind = int(status.get("natural_wind") or 0)
        self.ac.power_save = int(status.get("power_save") or 0)
        self.ac.against_cool = int(status.get("against_cool") or 0)
        self.ac.temp_mode_switch = 0
        self._state.update({
            "power": bool(status.get("power")),
            "mode": mode_name,
            "temperature": float(status.get("temp_set") or 26.0),
            "fan": wind_name,
            "up_down": bool(status.get("swing_ud")),
            "left_right": bool(status.get("swing_lr")),
            "wind_ud": int(status.get("wind_ud") or 0),
            "wind_lr": int(status.get("wind_lr") or 0),
            "indoor": status.get("temp_in"),
            "outdoor": status.get("temp_out"),
            "sleep": int(status.get("sleep") or 0),
            "turbo": bool(status.get("strong")),
            "eco": bool(status.get("eco")),
            "elec_heat": bool(status.get("elec_heat")),
            "natural_wind": bool(status.get("natural_wind")),
            "power_save": bool(status.get("power_save")),
            "against_cool": bool(status.get("against_cool")),
            "screen": int(status.get("screen") or 0),
            "error": None,
        })

    def _apply_angle(self, angles):
        for key in ("ud", "lr"):
            if key in angles:
                current = dict(self._state.get("angle_" + key) or {})
                current.update(angles[key])
                self._state["angle_" + key] = current

    def _apply_props(self, values):
        props = dict(self._state.get("props") or {})
        for (ident, sub), data in (values or {}).items():
            key = "%02X/%02X" % (int(ident) & 0xFF, int(sub) & 0xFF)
            props[key] = None if not data else int(data[0])
        self._state["props"] = props

    # ---------------- 业务操作
    def request(self, mutate, label, payload_builder=None, **extra):
        spec = {"mutate": mutate, "label": label, "payload_builder": payload_builder}
        spec.update(extra)
        self.put(("op", spec))

    def _start_op(self, spec):
        if self.phase != "biz" or self.hs is None:
            self.set_error("not connected")
            return
        # 属性帧是 fire-and-forget（不占 op 槽、不重传）
        if self.op is not None and not spec.get("fire_and_forget"):
            self.note("error")
            return
        try:
            if spec.get("kind") == "query":
                payload = build_query_frame(self._next_order(), 0)
            elif spec.get("payload_builder") is not None:
                payload = spec["payload_builder"](self._next_order())
            else:
                mutate = spec.get("mutate")
                if mutate is not None:
                    mutate(self.ac)
                self.ac.order = self._next_order()
                payload = build_control_frame(self.ac)
        except Exception as error:
            self.set_error(str(error))
            return
        if spec.get("fire_and_forget"):
            # 属性帧设备不回包：只写一帧，不建 op，过一秒用 0xB1 回读刷新
            try:
                frame = self.hs.build_biz(payload)
            except Exception as error:
                self.set_error(str(error))
                return
            if self.ble is None:
                self.set_error("not connected")
                return
            if not self.ble.write(frame):
                self.set_error("error")
                return
            for prop in spec.get("query_props") or ():
                if prop not in self._angle_props:
                    self._angle_props.append(prop)
            self._angle_due = _now() + 1.0
            self.note("ok")
            return
        self.op = {"payload": payload, "label": spec.get("label", ""), "tries": 0,
                   "next": _now(), "deadline": _now() + 30.0}
        self._send_op()

    def _next_order(self):
        self.order = self.order % 255 + 1
        return self.order

    def queue_angle_query(self, delay=0.0):
        """把角度/属性查询排进发送队列：一次带多个属性的 0xB1 设备不回包，只能逐个发。"""
        self._angle_props = list(QUERY_PROPS)
        self._angle_due = _now() + float(delay or 0.0)

    def send_raw(self, payload):
        """直接写一帧业务数据：不进 op 队列、不重传。"""
        hs = self.hs
        if hs is None or self.phase != "biz" or self.ble is None:
            return False
        try:
            frame = hs.build_biz(payload)
            return bool(self.ble.write(frame))
        except Exception as error:
            _log("send raw", error)
            return False

    def _send_op(self):
        op = self.op
        hs = self.hs
        if op is None or hs is None or self.ble is None:
            return
        try:
            frame = hs.build_biz(op["payload"])
        except Exception as error:
            self.set_error(str(error))
            return
        if not self.ble.write(frame):
            self.set_error("error")
            return
        op["tries"] += 1
        op["next"] = _now() + 3.0

    # ---------------- 定时重发
    def _tick(self):
        if self.ble is not None:
            self.ble.tick()
        now = _now()
        phase = self.phase
        due = now >= self._next_send
        op = self.op
        if phase == "c1" and due:
            if self._tries >= 15:
                self.set_error("timeout")
                self.phase = ""
                self._state["connection"] = "idle"
                return
            self._tries += 1
            self._next_send = now + 1.5
            hs = self.hs
            if hs is not None and self.ble is not None:
                self.ble.write(hs.build_c1())
        elif phase == "c2" and due:
            if self._tries >= 8:
                self.set_error("timeout")
                self.phase = ""
                self._state["connection"] = "idle"
                return
            self._tries += 1
            self._next_send = now + 1.2
            frame = getattr(self, "_c2_frame", None)
            if frame is not None and self.ble is not None:
                self.ble.write(frame)
        elif phase == "c3" and due:
            if self._tries >= 8:
                self.set_error("timeout")
                self.phase = ""
                self._state["connection"] = "idle"
                return
            self._tries += 1
            self._next_send = now + 1.2
            frame = getattr(self, "_c3_frame", None)
            if frame is not None and self.ble is not None:
                self.ble.write(frame)
        if phase == "biz" and self._angle_props and now >= self._angle_due:
            props = self._angle_props.pop(0)
            self._angle_due = now + 0.35
            self.send_raw(build_property_query([props]))
        if op is not None and now >= op["next"]:
            if op["tries"] >= 4 or now >= op["deadline"]:
                self.op = None
                self.set_error("timeout")
            else:
                self._send_op()


_ENGINE = Engine()


def start():
    """启动引擎（HTTP 服务起来时调用一次即可，重复调用无副作用）。"""
    return _rpc({"ok": _ENGINE.start()})


def prepare_ble():
    """在 WiFi 初始化之前激活 BLE 控制器（否则 BLE assert emi.c 164 硬复位）。"""
    try:
        _ENGINE.start()
        link = _ENGINE.ble
        if link is None:
            link = BleLink(_ENGINE)
            _ENGINE.ble = link
        ok = link._ensure_ble() is not None
        return _rpc({"ok": ok, "error": _ENGINE.snapshot().get("error")})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def init(files_dir=None):
    _ENGINE.start()
    return True


def state():
    _ENGINE.start()
    try:
        # 纯同步引擎：HTTP 轮询时顺手推进一次，处理 BLE 队列与定时查询
        _ENGINE.pump()
    except Exception:
        pass
    return _rpc(_ENGINE.snapshot())


def scan(timeout=8.0):
    """RPC：扫描指定秒数（阻塞），返回设备列表。"""
    try:
        if not _ENGINE.start():
            return _rpc({"ok": False, "error": _ENGINE.snapshot().get("error")})
        if not _ENGINE.ble.start_scan(float(timeout or 8.0)):
            return _rpc({"ok": False, "error": _ENGINE.snapshot().get("error")})
        _ENGINE.wait(float(timeout or 8.0))
        devices = _ENGINE.snapshot()["devices"]
        return _rpc({"ok": True, "devices": devices})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def _connected(engine):
    return engine._state["connection"] == "connected"


def connect(address, wait=25.0):
    """RPC：连接指定 MAC 并阻塞等握手完成，返回最终状态。"""
    try:
        if not _ENGINE.start():
            return _rpc({"ok": False, "error": _ENGINE.snapshot().get("error")})
        address = str(address or "").strip().upper()
        _ENGINE.put(("connect", address))
        deadline = _now() + float(wait or 25.0)
        while _now() < deadline:
            _ENGINE.pump()
            snapshot = _ENGINE.snapshot()
            if snapshot["connection"] == "connected":
                # 握手后有初始查询（0xC0），再等一会儿让状态落地
                _ENGINE.wait(1.5)
                return _rpc({"ok": True, "state": _ENGINE.snapshot()})
            if snapshot["connection"] == "idle" and snapshot.get("error"):
                return _rpc({"ok": False, "error": snapshot["error"],
                             "state": snapshot})
            time.sleep_ms(50)
        return _rpc({"ok": False, "error": "timeout", "state": _ENGINE.snapshot()})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def disconnect():
    _ENGINE.put(("disconnect", None))
    _ENGINE.pump()
    return _rpc({"ok": True})


def refresh(wait=12.0):
    """RPC：主动查询一次，等设备回包后返回状态。"""
    base = _ENGINE.done_count
    err_base = _ENGINE.error_seq
    _ENGINE.request(None, "query")

    def done(engine):
        return (engine.done_count > base or engine.error_seq > err_base or
                engine._state["connection"] != "connected")

    _ENGINE.wait(float(wait or 12.0), done)
    snapshot = _ENGINE.snapshot()
    if snapshot["connection"] != "connected":
        return _rpc({"ok": False, "error": snapshot.get("error") or "not connected", "state": snapshot})
    if _ENGINE.done_count > base:
        return _rpc({"ok": True, "state": snapshot})
    if _ENGINE.error_seq > err_base:
        return _rpc({"ok": False, "error": _ENGINE.log, "state": snapshot})
    return _rpc({"ok": False, "error": "timeout", "state": snapshot})


def power(on=True, wait=15.0):
    target = 1 if on else 0
    _ENGINE.request(lambda ac: setattr(ac, "run_status", target), "power")
    return _wait_state(wait)


def mode(name, wait=15.0):
    code = MODE_BY_NAME.get(str(name))
    if code is None:
        return _rpc({"ok": False, "error": "unknown"})
    _ENGINE.request(lambda ac: setattr(ac, "mode", code), "mode")
    return _wait_state(wait)


def temperature(value, wait=15.0):
    target = max(16.0, min(30.0, float(value)))

    def mutate(ac):
        ac.temp_set = target
        ac.temp_set2 = target

    _ENGINE.request(mutate, "temperature")
    return _wait_state(wait)


def fan(name, wait=15.0):
    code = WIND_BY_NAME.get(str(name))
    if code is None:
        return _rpc({"ok": False, "error": "unknown"})
    _ENGINE.request(lambda ac: setattr(ac, "wind_speed", code), "fan")
    return _wait_state(wait)


def swing(up_down=None, left_right=None, wait=15.0):
    snapshot = _ENGINE.snapshot()
    ud = 1 if (snapshot["up_down"] if up_down is None else bool(up_down)) else 0
    lr = 1 if (snapshot["left_right"] if left_right is None else bool(left_right)) else 0

    def mutate(ac):
        ac.left_up_down = ud
        ac.right_up_down = ud
        ac.left_left_right = lr
        ac.right_left_right = lr

    _ENGINE.request(mutate, "swing")
    return _wait_state(wait)


def _fixed_angle(kind, value):
    kind = str(kind or "").lower()
    if kind not in ("ud", "lr"):
        return False, "unknown"
    snapshot = _ENGINE.snapshot()
    if (snapshot.get("connection") or "idle") != "connected":
        return False, "not connected"
    value = snap_angle(value)
    prop = (0x09, 0x00) if kind == "ud" else (0x0A, 0x00)

    def send():
        _ENGINE.request(None, "angle",
                        lambda order: build_angle_payload(kind, value, order),
                        fire_and_forget=True, query_props=[prop])

    swinging = bool(snapshot.get("up_down") if kind == "ud" else snapshot.get("left_right"))
    if not swinging:
        send()
        return True, ""

    def stop_swing(ac):
        if kind == "ud":
            ac.left_up_down = 0
            ac.right_up_down = 0
        else:
            ac.left_left_right = 0
            ac.right_left_right = 0

    _ENGINE.request(stop_swing, "angle")
    _ENGINE.set_local("up_down" if kind == "ud" else "left_right", False)
    # 同步等待关摆风回包（pump 推进），最多 8 秒，之后再写角度
    deadline = _now() + 8.0
    while _now() < deadline:
        _ENGINE.pump()
        if _ENGINE.op is None:
            break
        time.sleep_ms(50)
    send()
    return True, ""


def wind_angle(kind="ud", value=None, wait=15.0):
    """RPC：下发固定风向角度。kind=ud/lr，value 吸附到 1/25/50/75/100 五档。"""
    kind = str(kind or "ud").lower()
    if value is None:
        return _rpc({"ok": False, "error": "invalid"})
    ok, error = _fixed_angle(kind, value)
    if not ok:
        return _rpc({"ok": False, "error": error})
    value = snap_angle(value)

    def done(engine):
        angle = engine._state.get("angle_" + kind) or {}
        return angle.get("cur") is not None and int(angle["cur"]) == value

    _ENGINE.wait(float(wait or 15.0), done)
    snapshot = _ENGINE.snapshot()
    angle = snapshot.get("angle_" + kind) or {}
    if angle.get("cur") is not None and int(angle["cur"]) == value:
        return _rpc({"ok": True, "angle": value, "state": snapshot})
    return _rpc({"ok": False, "error": "timeout", "angle": value,
                 "state": snapshot})


def query_angle(wait=8.0):
    """RPC：主动查询固定风向角度（逐个属性发 0xB1）。"""
    snapshot = _ENGINE.snapshot()
    if snapshot.get("connection") != "connected":
        return _rpc({"ok": False, "error": "not connected", "state": snapshot})
    _ENGINE.queue_angle_query()

    def done(engine):
        for key in ("ud", "lr"):
            angle = engine._state.get("angle_" + key) or {}
            if angle.get("up") is not None or angle.get("cur") is not None:
                return True
        return False

    _ENGINE.wait(float(wait or 8.0), done)
    snapshot = _ENGINE.snapshot()
    for key in ("ud", "lr"):
        angle = snapshot.get("angle_" + key) or {}
        if angle.get("up") is not None or angle.get("cur") is not None:
            return _rpc({"ok": True, "state": snapshot})
    return _rpc({"ok": False, "error": "timeout", "state": snapshot})


def screen_led(wait=12.0):
    """RPC：切换空调屏显（设备只认“切换”指令，发帧后回读 0xC0 的 screen）。"""
    snapshot = _ENGINE.snapshot()
    if snapshot.get("connection") != "connected":
        return _rpc({"ok": False, "error": "not connected", "state": snapshot})
    before = snapshot.get("screen")
    try:
        payload = build_screen_toggle(_ENGINE._next_order(), bool(snapshot.get("buzzer", True)))
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})
    if not _ENGINE.send_raw(payload):
        return _rpc({"ok": False, "error": "error", "state": _ENGINE.snapshot()})
    _ENGINE.wait(0.5)
    base = _ENGINE.done_count
    err_base = _ENGINE.error_seq
    _ENGINE.request(None, "query")

    def done(engine):
        return (engine.done_count > base or engine.error_seq > err_base or
                engine._state["connection"] != "connected")

    _ENGINE.wait(float(wait or 12.0), done)
    snap = _ENGINE.snapshot()
    if snap["connection"] != "connected":
        return _rpc({"ok": False, "error": snap.get("error") or "not connected", "state": snap})
    if _ENGINE.done_count > base:
        value = snap.get("screen")
        return _rpc({"ok": value is not None, "before": before, "screen": value,
                     "screen_on": None if value is None else int(value) != 7, "state": snap})
    if _ENGINE.error_seq > err_base:
        return _rpc({"ok": False, "error": _ENGINE.log,
                     "screen": snap.get("screen"), "state": snap})
    return _rpc({"ok": False, "error": "timeout",
                 "screen": snap.get("screen"), "state": snap})


def _send_feature(name, on=None):
    """下发一个美居功能开关；返回 (ok, 标签)。"""
    name = str(name or "")
    label = name
    if name in PROP_FEATURES:
        ident, sub = PROP_FEATURES[name]
        key = "%02X/%02X" % (ident, sub)
        current = (_ENGINE.snapshot().get("props") or {}).get(key)
        if name == "against_cool":
            value = (2 if int(current or 0) == 1 else 1) if on is None else int(on)
            if value not in (1, 2):
                return False, "invalid"
        else:
            value = (0 if int(current or 0) else 1) if on is None else (1 if on else 0)
        _ENGINE.request(None, label,
                        lambda order, i=ident, s=sub, v=value: build_prop_payload(i, s, v, order),
                        fire_and_forget=True, query_props=[(ident, sub)])
        # 属性帧不回包，先本地乐观翻转，0xB1 回读后再以设备值为准
        try:
            props = dict(_ENGINE.snapshot().get("props") or {})
            props[key] = int(value)
            _ENGINE.set_local("props", props)
        except Exception as error:
            _log("feature local", error)
        return True, label
    field = FRAME_FEATURES.get(name)
    if field is None:
        return False, "unknown"
    current = int(getattr(_ENGINE.ac, field) or 0)
    if on is None:
        target = 0 if current else 1
    else:
        target = 1 if on else 0

    def mutate(ac):
        setattr(ac, field, target)

    _ENGINE.request(mutate, label)
    _ENGINE.set_local(name, bool(target))
    return True, label


def feature(name, on=None, wait=0.0):
    """RPC：美居功能开关。name 见 FEATURE_LABELS，on 省略则取反。"""
    try:
        ok, label = _send_feature(name, on)
        if not ok:
            return _rpc({"ok": False, "error": label})
        _ENGINE.pump()
        if float(wait or 0) > 0:
            _ENGINE.wait(float(wait))
        return _rpc({"ok": True, "action": label, "state": _ENGINE.snapshot()})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def _apply_timing(ac, kind, minutes):
    kind = str(kind or "").lower()
    minutes = int(minutes or 0)
    ac.timing_type = 0
    ac.timing_on_switch = 0
    ac.timing_off_switch = 0
    ac.timing_on_minute = 0
    ac.timing_off_minute = 0
    ac.timing_is_valid = 0 if kind == "clear" else 1
    if kind == "off":
        ac.timing_off_switch = 1
        ac.timing_off_minute = minutes
    elif kind == "on":
        ac.timing_on_switch = 1
        ac.timing_on_minute = minutes
    _ENGINE.set_timing("" if kind == "clear" else kind, minutes)


def timing(kind, minutes=0, wait=15.0):
    """RPC：设备端定时。kind=off/on/clear，minutes 为“N 分钟后”。"""
    kind = str(kind or "").lower()
    minutes = int(minutes or 0)
    if kind not in ("off", "on", "clear"):
        return _rpc({"ok": False, "error": "unknown"})
    if kind != "clear" and minutes <= 0:
        return _rpc({"ok": False, "error": "invalid"})

    def mutate(ac):
        _apply_timing(ac, kind, minutes)

    label = "timing"
    _ENGINE.request(mutate, label)
    return _wait_state(wait)


_AUTO = {"loaded": False, "value": None}


def _load_auto(force=False):
    if _AUTO["loaded"] and not force:
        return _AUTO["value"]
    value = None
    try:
        handle = open("midea_auto.json")
        data = json.loads(handle.read() or "{}")
        handle.close()
        address = str(data.get("address") or "").strip().upper()
        if address:
            value = {"address": address, "name": str(data.get("name") or "")}
    except Exception:
        pass
    _AUTO["value"] = value
    _AUTO["loaded"] = True
    return value


def _save_auto(address, name=""):
    address = str(address or "").strip().upper()
    value = {"address": address, "name": str(name or "")} if address else None
    _AUTO["value"] = value
    _AUTO["loaded"] = True
    try:
        handle = open("midea_auto.json", "w")
        handle.write(json.dumps(value or {}))
        handle.close()
    except Exception as error:
        _log("save auto", error)
    return value


def get_auto():
    return _rpc({"ok": True, "auto": _load_auto(force=True)})


def set_auto(address, name=""):
    try:
        return _rpc({"ok": True, "auto": _save_auto(address, name)})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def clear_auto():
    try:
        return _rpc({"ok": True, "auto": _save_auto(None)})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def _wait_state(wait):
    """等到本次操作完成或出错，最多 wait 秒（阻塞推进）。"""
    base = _ENGINE.done_count
    err_base = _ENGINE.error_seq

    def done(engine):
        if engine._state["connection"] != "connected":
            return True
        return engine.done_count > base or engine.error_seq > err_base

    _ENGINE.wait(float(wait or 15.0), done)
    snapshot = _ENGINE.snapshot()
    if snapshot["connection"] != "connected":
        return _rpc({"ok": False, "error": snapshot.get("error") or "not connected",
                     "state": snapshot})
    if _ENGINE.done_count > base:
        return _rpc({"ok": True, "state": snapshot})
    if _ENGINE.error_seq > err_base:
        return _rpc({"ok": False, "error": _ENGINE.log, "state": snapshot})
    return _rpc({"ok": False, "error": "timeout", "state": snapshot})
