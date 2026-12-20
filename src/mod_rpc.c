/*
 * mod_rpc.c - Built-in HTTP static/WS/RPC + MQTT RPC for ESP32-C3
 *
 * This module replaces the old Python asyncio HTTP implementation:
 *   - HTTP server on port 80 (static files, /ws WebSocket echo, /-<code> RPC, /token)
 *   - MQTT 3.1.1 RPC client (multiple plain 1883 brokers, req_id dedup)
 *
 * Network I/O runs in a dedicated FreeRTOS task which never calls into the
 * MicroPython API.  Anything that needs Python (exec, VFS access, ws_handler)
 * is scheduled onto the MicroPython main task via mp_sched_schedule_node(),
 * so all Python execution stays single-threaded and BLE / main flow safe.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <stdbool.h>
#include <errno.h>
#include <stddef.h>
#include <strings.h>
#include <fcntl.h>

#include "py/runtime.h"
#include "py/obj.h"
#include "py/objstr.h"
#include "py/objtuple.h"
#include "py/objlist.h"
#include "py/builtin.h"
#include "py/stream.h"
#include "py/mphal.h"
#include "py/gc.h"
#include "py/mpprint.h"
#include "py/nlr.h"
#include "extmod/vfs.h"

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"

#include "lwip/sockets.h"
#include "lwip/netdb.h"
#include "netinet/in.h"
#include "arpa/inet.h"

#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "esp_mac.h"
#include "mbedtls/md.h"

#include "mod_rpc.h"

/* ------------------------------------------------------------------------- */
/* Configuration                                                              */
/* ------------------------------------------------------------------------- */

#define RPC_HTTP_PORT_DEFAULT 80
#define RPC_MAX_CONN          3   /* active HTTP (1) + WebSocket connections */
#define RPC_MAX_WS            2
#define RPC_HTTP_BUF_SIZE     2048
#define RPC_WS_BUF_SIZE       1024
#define RPC_JOB_DATA          2048
#define RPC_JOB_AUX           160
#define RPC_MAX_JOBS          2
#define RPC_MAX_BROKERS       5   /* 实测 4 稳定；5 单次可用，8 待后续内存优化 */
#define RPC_HOST_LEN          48
#define RPC_SCRATCH_SIZE      1024  /* MQTT RPC code/result scratch */
#define RPC_NET_STACK_WORDS   3584  /* ESP-IDF xTaskCreate 栈单位是字节（压测后 high-water 约剩 2KB） */
#define RPC_FILE_CHUNK        2048
#define RPC_DEDUP_N           16
#define RPC_DEDUP_TTL_MS      150000

#define RPC_STAT_VER "2.0"

/* job kinds */
enum {
    JOB_KIND_NONE = 0,
    JOB_HTTP_RPC,
    JOB_MQTT_RPC,
    JOB_FILE_READ,
    JOB_WS_DATA,
};

/* job states */
enum {
    JOB_FREE = 0,
    JOB_FILLING,
    JOB_PENDING,
    JOB_RUNNING,
    JOB_DONE,
};

/* connection modes */
enum {
    CONN_FREE = 0,
    CONN_HTTP,
    CONN_WS,
};

/* HTTP sub states */
enum {
    HTTP_ST_READ = 0,
    HTTP_ST_WAIT_JOB,
};

/* MQTT broker states */
enum {
    MQ_DOWN = 0,
    MQ_CONNECTING,
    MQ_WAIT_CONNACK,
    MQ_WAIT_SUBACK,
    MQ_READY,
};

/* MQTT parser stages */
enum {
    MQ_P_HDR1 = 0,
    MQ_P_REMLEN,
    MQ_P_TOPICLEN,
    MQ_P_TOPIC,
    MQ_P_PKTID,
    MQ_P_PAYLOAD,
    MQ_P_DISCARD,
};

typedef struct {
    mp_sched_node_t sched;
    volatile uint8_t state;
    uint8_t kind;
    uint8_t ok;
    uint8_t dup;
    uint8_t head_only;
    uint8_t opcode;       /* WS opcode */
    int8_t conn;          /* owning connection index or -1 */
    int8_t broker;        /* owning broker index or -1 */
    uint32_t offset;      /* file offset */
    uint32_t file_size;
    uint32_t data_len;
    char aux[RPC_JOB_AUX];     /* MQTT reply_topic / file path */
    char data[RPC_JOB_DATA];   /* code / raw payload / result / file bytes */
} rpc_job_t;

typedef struct {
    int fd;
    uint8_t mode;         /* CONN_* */
    uint8_t http_state;
    uint8_t ws_wait_job;  /* 1 if waiting a WS_DATA job */
    uint32_t t0;          /* accept/request start ms */
    uint32_t deadline;
    uint16_t buf_len;
    int8_t ws_job;        /* job index used while waiting for ws handler */
    uint8_t ws_opcode;
} rpc_conn_t;

typedef struct {
    char host[RPC_HOST_LEN];
    uint16_t port;
    int fd;
    uint8_t state;
    uint8_t ping_pending;
    uint8_t hs_len;
    uint8_t hs_need;
    uint8_t hs_buf[8];
    uint32_t next_retry;
    uint32_t backoff;
    uint32_t ip_be;       /* 缓存解析到的 IPv4，避免重连时阻塞 DNS */
    uint32_t last_tx;
    uint32_t last_rx;
    uint32_t ping_at;
    uint32_t deadline;
} rpc_broker_t;

typedef struct {
    char topic[RPC_JOB_AUX];
    char reply_topic[RPC_JOB_AUX];
    char client_id[32];
    char host[RPC_MAX_BROKERS][RPC_HOST_LEN];
    uint16_t port[RPC_MAX_BROKERS];
    uint8_t nbrokers;
} rpc_cfg_t;

/* ------------------------------------------------------------------------- */
/* Global state                                                               */
/* ------------------------------------------------------------------------- */

static struct {
    uint32_t free_bytes;
    uint32_t low_bytes;
    uint32_t req;
    uint32_t err;
    uint32_t reap;
} g_stat = {0, 0, 0, 0, 0};

static int g_port = RPC_HTTP_PORT_DEFAULT;
static volatile uint8_t g_stop = 0;
static volatile uint8_t g_task_running = 0;
static TaskHandle_t g_net_task = NULL;
static SemaphoreHandle_t g_mtx = NULL;

static rpc_job_t g_jobs[RPC_MAX_JOBS];
static rpc_conn_t g_conns[RPC_MAX_CONN];
static rpc_broker_t g_brokers[RPC_MAX_BROKERS];

static int g_listen_fd = -1;
static int g_http_conn = -1;      /* index of active HTTP connection */
static int g_http_enabled = 1;
static int g_http_bound_port = 0;
static uint32_t g_http_next_bind = 0;
static char g_rpc_key[32] = "-";
static char g_http_buf[RPC_HTTP_BUF_SIZE];

/* WebSocket shared receive state (one frame at a time) */
static int g_ws_owner = -1;
static uint8_t g_ws_buf[RPC_WS_BUF_SIZE];
static uint8_t g_ws_hdr[8];
static uint8_t g_ws_hdr_pos;
static uint8_t g_ws_stage;
static uint8_t g_ws_opcode;
static uint16_t g_ws_need;
static uint16_t g_ws_pos;
static uint8_t g_ws_mask[4];
static uint32_t g_ws_deadline;

/* MQTT config staging */
static rpc_cfg_t g_cfg_stage;
static volatile uint8_t g_cfg_pending = 0;
static rpc_cfg_t g_cfg;
static volatile uint8_t g_mqtt_enabled = 0;

/* MQTT shared rx state (one broker packet at a time) */
static int g_mq_owner = -1;
static uint8_t g_mq_io[512];
static uint16_t g_mq_io_len, g_mq_io_pos;
static uint8_t g_mq_stage;
static uint8_t g_mq_type, g_mq_flags, g_mq_qos;
static uint32_t g_mq_rem, g_mq_rem_mult, g_mq_pos;
static uint16_t g_mq_topic_len, g_mq_pktid;
static uint32_t g_mq_payload_len;
static int8_t g_mq_job;
static uint8_t g_mq_tx[256];

/* dedup ring, only touched from the MicroPython main task */
static struct {
    char id[24];
    uint64_t ts;
} g_dedup[RPC_DEDUP_N];
static uint8_t g_dedup_next = 0;

MP_REGISTER_ROOT_POINTER(mp_obj_t rpc_globals);

/* ------------------------------------------------------------------------- */
/* Small helpers                                                              */
/* ------------------------------------------------------------------------- */

static uint32_t now_ms(void) {
    return (uint32_t)(esp_timer_get_time() / 1000);
}

static void stat_update_free(uint32_t free_bytes) {
    g_stat.free_bytes = free_bytes;
    if (g_stat.low_bytes == 0 || free_bytes < g_stat.low_bytes) {
        g_stat.low_bytes = free_bytes;
    }
}

static void set_nonblocking(int fd) {
    int fl = fcntl(fd, F_GETFL, 0);
    if (fl >= 0) {
        fcntl(fd, F_SETFL, fl | O_NONBLOCK);
    }
}

static int sock_send_all(int fd, const void *buf, size_t len, int timeout_ms) {
    const uint8_t *p = (const uint8_t *)buf;
    uint64_t deadline = (uint64_t)now_ms() + (uint64_t)timeout_ms;
    while (len > 0) {
        int n = send(fd, p, len, 0);
        if (n > 0) {
            p += n;
            len -= (size_t)n;
            continue;
        }
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            int64_t rem = (int64_t)deadline - (int64_t)now_ms();
            if (rem <= 0) {
                return -1;
            }
            fd_set wf;
            FD_ZERO(&wf);
            FD_SET(fd, &wf);
            struct timeval tv;
            tv.tv_sec = (time_t)(rem / 1000);
            tv.tv_usec = (suseconds_t)((rem % 1000) * 1000);
            int r = select(fd + 1, NULL, &wf, NULL, &tv);
            if (r <= 0) {
                return -1;
            }
            continue;
        }
        return -1;
    }
    return 0;
}

static void mtx_lock(void) {
    if (g_mtx) {
        xSemaphoreTake(g_mtx, portMAX_DELAY);
    }
}

static void mtx_unlock(void) {
    if (g_mtx) {
        xSemaphoreGive(g_mtx);
    }
}

static int hexval(int c) {
    if (c >= '0' && c <= '9') {
        return c - '0';
    }
    if (c >= 'a' && c <= 'f') {
        return c - 'a' + 10;
    }
    if (c >= 'A' && c <= 'F') {
        return c - 'A' + 10;
    }
    return -1;
}

/* URL percent-decode, keeping '+' literal (compatible with rpc.py) */
static size_t url_decode(const char *src, size_t slen, char *dst, size_t dcap) {
    size_t o = 0;
    for (size_t i = 0; i < slen && o + 1 < dcap; i++) {
        char c = src[i];
        if (c == '%' && i + 2 < slen) {
            int h = hexval((unsigned char)src[i + 1]);
            int l = hexval((unsigned char)src[i + 2]);
            if (h >= 0 && l >= 0) {
                dst[o++] = (char)((h << 4) | l);
                i += 2;
                continue;
            }
        }
        dst[o++] = c;
    }
    dst[o] = 0;
    return o;
}

static const char *path_ext(const char *path) {
    const char *dot = NULL;
    for (const char *p = path; *p; p++) {
        if (*p == '.') {
            dot = p;
        } else if (*p == '/' || *p == '?') {
            dot = NULL;
        }
    }
    return dot ? dot + 1 : "";
}

static const char *ctype_for_path(const char *path) {
    const char *e = path_ext(path);
    if (!strcmp(e, "html") || !strcmp(e, "htm")) return "text/html; charset=utf-8";
    if (!strcmp(e, "js") || !strcmp(e, "mjs")) return "application/javascript; charset=utf-8";
    if (!strcmp(e, "css")) return "text/css; charset=utf-8";
    if (!strcmp(e, "json")) return "application/json; charset=utf-8";
    if (!strcmp(e, "txt") || !strcmp(e, "log")) return "text/plain; charset=utf-8";
    if (!strcmp(e, "svg")) return "image/svg+xml";
    if (!strcmp(e, "ico")) return "image/x-icon";
    if (!strcmp(e, "png")) return "image/png";
    if (!strcmp(e, "jpg") || !strcmp(e, "jpeg")) return "image/jpeg";
    if (!strcmp(e, "gif")) return "image/gif";
    if (!strcmp(e, "wasm")) return "application/wasm";
    if (!strcmp(e, "woff2")) return "font/woff2";
    return "application/octet-stream";
}

/* ------------------------------------------------------------------------- */
/* Base64 + SHA1 for WebSocket handshake                                      */
/* ------------------------------------------------------------------------- */

static void b64_encode(const uint8_t *in, size_t len, char *out) {
    static const char tbl[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    size_t o = 0;
    for (size_t i = 0; i < len; i += 3) {
        uint32_t v = (uint32_t)in[i] << 16;
        if (i + 1 < len) v |= (uint32_t)in[i + 1] << 8;
        if (i + 2 < len) v |= in[i + 2];
        out[o++] = tbl[(v >> 18) & 63];
        out[o++] = tbl[(v >> 12) & 63];
        out[o++] = (i + 1 < len) ? tbl[(v >> 6) & 63] : '=';
        out[o++] = (i + 2 < len) ? tbl[v & 63] : '=';
    }
    out[o] = 0;
}

static int ws_make_accept(const char *key, char *out, size_t cap) {
    static const char *guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
    char tmp[128];
    size_t kl = strlen(key);
    if (kl + 36 >= sizeof(tmp)) {
        return -1;
    }
    memcpy(tmp, key, kl);
    memcpy(tmp + kl, guid, 36);
    uint8_t digest[20];
    const mbedtls_md_info_t *md = mbedtls_md_info_from_type(MBEDTLS_MD_SHA1);
    if (!md) {
        return -1;
    }
    if (mbedtls_md(md, (const unsigned char *)tmp, kl + 36, digest) != 0) {
        return -1;
    }
    if (cap < 29) {
        return -1;
    }
    b64_encode(digest, 20, out);
    return 0;
}

/* ------------------------------------------------------------------------- */
/* Job helpers (network task allocates, main task executes)                   */
/* ------------------------------------------------------------------------- */

static void rpc_job_cb(mp_sched_node_t *node);

static int job_alloc(uint8_t kind) {
    for (int i = 0; i < RPC_MAX_JOBS; i++) {
        if (g_jobs[i].state == JOB_FREE) {
            memset(&g_jobs[i], 0, sizeof(rpc_job_t));
            g_jobs[i].kind = kind;
            g_jobs[i].state = JOB_FILLING;
            g_jobs[i].conn = -1;
            g_jobs[i].broker = -1;
            return i;
        }
    }
    return -1;
}

static void job_schedule(int idx) {
    rpc_job_t *job = &g_jobs[idx];
    job->state = JOB_PENDING;
    mp_sched_schedule_node(&job->sched, rpc_job_cb);
    mp_hal_wake_main_task();
}

static void job_free(int idx) {
    if (idx >= 0 && idx < RPC_MAX_JOBS) {
        g_jobs[idx].state = JOB_FREE;
    }
}

/* ------------------------------------------------------------------------- */
/* Main-task Python helpers                                                   */
/* ------------------------------------------------------------------------- */

typedef struct {
    char *buf;
    size_t cap;
    size_t pos;
} cap_print_t;

static void cap_print_strn(void *data, const char *str, size_t len) {
    cap_print_t *p = (cap_print_t *)data;
    size_t avail = (p->cap > p->pos + 1) ? (p->cap - p->pos - 1) : 0;
    if (len > avail) {
        len = avail;
    }
    if (len > 0) {
        memcpy(p->buf + p->pos, str, len);
        p->pos += len;
    }
    p->buf[p->pos] = 0;
}

static void obj_to_text(mp_obj_t obj, char *out, size_t cap, size_t *out_len) {
    size_t n = 0;
    if (cap == 0) {
        if (out_len) *out_len = 0;
        return;
    }
    out[0] = 0;
    if (mp_obj_is_str(obj)) {
        size_t len = 0;
        const char *s = mp_obj_str_get_data(obj, &len);
        if (len > cap - 1) {
            len = cap - 1;
        }
        memcpy(out, s, len);
        n = len;
        out[n] = 0;
    } else if (mp_obj_is_type(obj, &mp_type_bytes) || mp_obj_is_type(obj, &mp_type_bytearray)) {
        mp_buffer_info_t bi;
        if (mp_get_buffer(obj, &bi, MP_BUFFER_READ)) {
            size_t len = bi.len;
            if (len > cap - 1) {
                len = cap - 1;
            }
            memcpy(out, bi.buf, len);
            n = len;
            out[n] = 0;
        } else {
            cap_print_t p = {out, cap, 0};
            mp_print_t print = {&p, cap_print_strn};
            mp_obj_print_helper(&print, obj, PRINT_REPR);
            n = p.pos;
        }
    } else {
        cap_print_t p = {out, cap, 0};
        mp_print_t print = {&p, cap_print_strn};
        mp_obj_print_helper(&print, obj, PRINT_REPR);
        n = p.pos;
    }
    if (out_len) *out_len = n;
}

/* Execute code in RPC globals, sharing one namespace for globals and locals
 * like the local rpc_executor.py (globals() == locals()).  A fresh locals
 * dict would drop imports/assignments after each request and hide top-level
 * names from functions defined in the same request.
 * Returns 0 on success (result text in out), -1 on exception (repr in out). */
static int rpc_exec(const char *code, char *out, size_t out_cap, size_t *out_len) {
    nlr_buf_t nlr;
    if (nlr_push(&nlr) == 0) {
        mp_obj_t globals = MP_STATE_VM(rpc_globals);
        if (globals == MP_OBJ_NULL) {
            globals = MP_OBJ_FROM_PTR(&MP_STATE_VM(dict_main));
        }
        mp_obj_t locals = globals;
        mp_obj_t src = mp_obj_new_str(code, strlen(code));
        mp_obj_t args[3] = {src, globals, locals};
        mp_call_function_n_kw(MP_OBJ_FROM_PTR(&mp_builtin_exec_obj), 3, 0, args);
        mp_map_elem_t *e = mp_map_lookup(mp_obj_dict_get_map(locals),
            MP_OBJ_NEW_QSTR(MP_QSTR_r), MP_MAP_LOOKUP);
        if (e) {
            obj_to_text(e->value, out, out_cap, out_len);
        } else {
            const char *msg = "can not found r in locals()";
            size_t l = strlen(msg);
            if (l > out_cap - 1) l = out_cap - 1;
            memcpy(out, msg, l);
            out[l] = 0;
            if (out_len) *out_len = l;
        }
        nlr_pop();
        return 0;
    } else {
        mp_obj_t exc = MP_OBJ_FROM_PTR(nlr.ret_val);
        obj_to_text(exc, out, out_cap, out_len);
        return -1;
    }
}

static mp_obj_t dict_get_qstr(mp_obj_t dict, qstr key) {
    if (!mp_obj_is_type(dict, &mp_type_dict)) {
        return MP_OBJ_NULL;
    }
    mp_map_elem_t *e = mp_map_lookup(mp_obj_dict_get_map(dict),
        MP_OBJ_NEW_QSTR(key), MP_MAP_LOOKUP);
    return e ? e->value : MP_OBJ_NULL;
}

static void copy_obj_str(mp_obj_t obj, char *dst, size_t cap, size_t *len_out) {
    size_t len = 0;
    const char *s = mp_obj_str_get_data(obj, &len);
    if (len > cap - 1) len = cap - 1;
    memcpy(dst, s, len);
    dst[len] = 0;
    if (len_out) *len_out = len;
}

static void buf_append(char *buf, size_t cap, size_t *pos, const char *s) {
    size_t l = strlen(s);
    if (*pos + l >= cap) {
        l = (cap > *pos + 1) ? (cap - *pos - 1) : 0;
    }
    if (l > 0) {
        memcpy(buf + *pos, s, l);
        *pos += l;
    }
    buf[*pos] = 0;
}

static void buf_append_u64(char *buf, size_t cap, size_t *pos, uint64_t v) {
    char tmp[24];
    size_t n = 0;
    if (v == 0) {
        tmp[n++] = '0';
    } else {
        while (v > 0 && n < sizeof(tmp)) {
            tmp[n++] = (char)('0' + (int)(v % 10));
            v /= 10;
        }
    }
    while (n > 0) {
        char c = tmp[--n];
        if (*pos + 1 < cap) {
            buf[(*pos)++] = c;
        }
    }
    buf[*pos] = 0;
}

static void buf_append_escaped(char *buf, size_t cap, size_t *pos, const char *s, size_t len) {
    for (size_t i = 0; i < len && *pos + 7 < cap; i++) {
        unsigned char c = (unsigned char)s[i];
        if (c == '"' || c == '\\') {
            buf[(*pos)++] = '\\';
            buf[(*pos)++] = (char)c;
        } else if (c == '\n') {
            buf[(*pos)++] = '\\';
            buf[(*pos)++] = 'n';
        } else if (c == '\r') {
            buf[(*pos)++] = '\\';
            buf[(*pos)++] = 'r';
        } else if (c == '\t') {
            buf[(*pos)++] = '\\';
            buf[(*pos)++] = 't';
        } else if (c < 0x20) {
            *pos += (size_t)snprintf(buf + *pos, cap - *pos, "\\u%04x", c);
        } else {
            buf[(*pos)++] = (char)c;
        }
    }
    buf[*pos] = 0;
}

/* dedup in main task */
static int dedup_check_add(const char *id) {
    uint64_t now = esp_timer_get_time() / 1000;
    for (int i = 0; i < RPC_DEDUP_N; i++) {
        if (g_dedup[i].id[0] && now - g_dedup[i].ts < RPC_DEDUP_TTL_MS
            && strcmp(g_dedup[i].id, id) == 0) {
            return 1;
        }
    }
    strncpy(g_dedup[g_dedup_next].id, id, sizeof(g_dedup[0].id) - 1);
    g_dedup[g_dedup_next].id[sizeof(g_dedup[0].id) - 1] = 0;
    g_dedup[g_dedup_next].ts = now;
    g_dedup_next = (uint8_t)((g_dedup_next + 1) % RPC_DEDUP_N);
    return 0;
}

static uint64_t now_unix_ms(void) {
    uint64_t mono = (uint64_t)(esp_timer_get_time() / 1000);
    uint64_t sec = 0;
    nlr_buf_t nlr;
    if (nlr_push(&nlr) == 0) {
        mp_obj_t tmod = mp_import_name(MP_QSTR_time, mp_const_none, MP_OBJ_NEW_SMALL_INT(0));
        mp_obj_t dest[2];
        mp_load_method(tmod, MP_QSTR_time, dest);
        mp_obj_t r = mp_call_method_n_kw(0, 0, dest);
        sec = (uint64_t)mp_obj_get_int(r);
        nlr_pop();
    }
    /* MicroPython time.time() is seconds since 2000-01-01; convert to Unix epoch */
    return (sec + 946684800ULL) * 1000ULL + (mono % 1000ULL);
}

static size_t mqtt_put_varint(uint8_t *buf, uint32_t v);

/* 在 job->data 内预留 MQTT PUBLISH 头 + topic 的前缀空间，构建 JSON 回包后
 * 直接拼成完整 PUBLISH 包并搬回缓冲区开头，后续只需一次 send 发出。
 * 旧的 >512 字节多段发送在 WiFi 抖动/低内存时会超时并触发 mqtt_broker_fail。 */
static void build_mqtt_response(rpc_job_t *job, const char *req_id, int ok,
    const char *result, const char *err) {
    size_t tl = strlen(job->aux);
    size_t headroom = 8 + 2 + tl;   /* 固定头最多 1+4 字节，再加 topic 长度 + topic 及余量 */
    char *out = job->data + headroom;
    size_t cap = RPC_JOB_DATA - headroom;
    size_t pos = 0;
    uint64_t ms = now_unix_ms();

    buf_append(out, cap, &pos, "{\"req_id\":\"");
    buf_append_escaped(out, cap, &pos, req_id, strlen(req_id));
    buf_append(out, cap, &pos, "\",\"r\":");
    if (ok) {
        /* reserve space for the JSON tail */
        size_t reserve = 220;
        size_t maxpos = (cap > reserve) ? (cap - reserve) : cap;
        buf_append(out, cap, &pos, "\"");
        buf_append_escaped(out, maxpos, &pos, result, strlen(result));
        buf_append(out, cap, &pos, "\"");
    } else {
        buf_append(out, cap, &pos, "null");
    }
    buf_append(out, cap, &pos, ",\"stdout\":\"\",\"ok\":");
    buf_append(out, cap, &pos, ok ? "true" : "false");
    if (!ok) {
        buf_append(out, cap, &pos, ",\"error\":\"");
        buf_append_escaped(out, cap - 8, &pos, err ? err : "error", strlen(err ? err : "error"));
        buf_append(out, cap, &pos, "\"");
    }
    buf_append(out, cap, &pos, ",\"server_time\":");
    buf_append_u64(out, cap, &pos, ms);
    buf_append(out, cap, &pos, ",\"server_from\":\"");
    const char *from = (job->broker >= 0 && job->broker < RPC_MAX_BROKERS)
        ? g_brokers[job->broker].host : "";
    buf_append_escaped(out, cap - 8, &pos, from, strlen(from));
    buf_append(out, cap, &pos, "\"}");

    /* 在 JSON 前面拼 MQTT PUBLISH 固定头 + topic */
    uint32_t rem = (uint32_t)(2 + tl + pos);
    uint8_t vh[5];
    size_t vhlen = mqtt_put_varint(vh, rem);
    size_t prelen = 1 + vhlen + 2 + tl;
    size_t start = headroom - prelen;
    uint8_t *p = (uint8_t *)job->data + start;
    *p++ = 0x30;
    memcpy(p, vh, vhlen); p += vhlen;
    *p++ = (uint8_t)(tl >> 8);
    *p++ = (uint8_t)(tl & 0xff);
    if (tl > 0) { memcpy(p, job->aux, tl); p += tl; }
    size_t total = prelen + pos;
    memmove(job->data, job->data + start, total);
    job->data_len = (uint32_t)total;
}

static char g_scratch[RPC_SCRATCH_SIZE];

static void job_do_http_rpc(rpc_job_t *job) {
    size_t rlen = 0;
    int rc = rpc_exec(job->data, job->data, RPC_JOB_DATA, &rlen);
    job->ok = (rc == 0);
    job->data_len = (uint32_t)rlen;
    g_stat.req++;
    if (rc != 0) {
        g_stat.err++;
    }
}

static void job_do_mqtt_rpc(rpc_job_t *job) {
    char req_id[64];
    char reply_topic[RPC_JOB_AUX];
    req_id[0] = 0;
    reply_topic[0] = 0;

    nlr_buf_t nlr;
    if (nlr_push(&nlr) != 0) {
        job->ok = 0;
        job->data_len = 0;
        return;
    }

    /* parse JSON request */
    mp_obj_t json_mod = mp_import_name(MP_QSTR_json, mp_const_none, MP_OBJ_NEW_SMALL_INT(0));
    mp_obj_t dest[3];
    mp_load_method(json_mod, MP_QSTR_loads, dest);
    dest[2] = mp_obj_new_str(job->data, job->data_len);
    mp_obj_t req = mp_call_method_n_kw(1, 0, dest);

    mp_obj_t req_id_obj = dict_get_qstr(req, MP_QSTR_req_id);
    if (req_id_obj == MP_OBJ_NULL || !mp_obj_is_str(req_id_obj)) {
        nlr_pop();
        job->dup = 1;
        job->data_len = 0;
        return;
    }
    size_t rid_len = 0;
    const char *rid = mp_obj_str_get_data(req_id_obj, &rid_len);
    /* strip "|signature" */
    size_t base_len = 0;
    while (base_len < rid_len && rid[base_len] != '|') {
        base_len++;
    }
    if (base_len >= sizeof(req_id)) {
        base_len = sizeof(req_id) - 1;
    }
    memcpy(req_id, rid, base_len);
    req_id[base_len] = 0;

    /* dedup */
    if (dedup_check_add(req_id)) {
        nlr_pop();
        job->dup = 1;
        job->data_len = 0;
        return;
    }

    /* reply topic */
    mp_obj_t rt_obj = dict_get_qstr(req, MP_QSTR_reply_topic);
    if (rt_obj != MP_OBJ_NULL && mp_obj_is_str(rt_obj)) {
        copy_obj_str(rt_obj, reply_topic, sizeof(reply_topic), NULL);
    } else {
        strncpy(reply_topic, g_cfg.reply_topic, sizeof(reply_topic) - 1);
        reply_topic[sizeof(reply_topic) - 1] = 0;
    }
    strncpy(job->aux, reply_topic, sizeof(job->aux) - 1);
    job->aux[sizeof(job->aux) - 1] = 0;

    /* code */
    mp_obj_t code_obj = dict_get_qstr(req, MP_QSTR_code);
    if (code_obj == MP_OBJ_NULL || !mp_obj_is_str(code_obj)) {
        build_mqtt_response(job, req_id, 0, "", "missing code");
        nlr_pop();
        return;
    }
    size_t code_len = 0;
    const char *code = mp_obj_str_get_data(code_obj, &code_len);
    if (code_len >= RPC_SCRATCH_SIZE) {
        build_mqtt_response(job, req_id, 0, "", "code too long");
        nlr_pop();
        return;
    }
    memcpy(g_scratch, code, code_len);
    g_scratch[code_len] = 0;

    size_t rlen = 0;
    int rc = rpc_exec(g_scratch, g_scratch, RPC_SCRATCH_SIZE, &rlen);
    g_stat.req++;
    if (rc == 0) {
        build_mqtt_response(job, req_id, 1, g_scratch, "");
    } else {
        g_stat.err++;
        build_mqtt_response(job, req_id, 0, "", g_scratch);
    }
    nlr_pop();
}

static void job_do_file_read(rpc_job_t *job) {
    job->ok = 0;
    job->data_len = 0;
    nlr_buf_t nlr;
    if (nlr_push(&nlr) != 0) {
        return;
    }
    mp_obj_t p = mp_obj_new_str(job->aux, strlen(job->aux));
    mp_obj_t st = mp_vfs_stat(p);
    size_t nitems = 0;
    mp_obj_t *items = NULL;
    mp_obj_tuple_get(st, &nitems, &items);
    if (nitems < 7) {
        nlr_pop();
        return;
    }
    uint32_t fsize = (uint32_t)mp_obj_get_int(items[6]);
    job->file_size = fsize;
    if (job->offset >= fsize) {
        job->ok = 1;
        job->data_len = 0;
        nlr_pop();
        return;
    }
    mp_obj_t args[2];
    args[0] = p;
    args[1] = mp_obj_new_str("rb", 2);
    mp_map_t kw_args;
    mp_map_init(&kw_args, 0);
    mp_obj_t f = mp_vfs_open(2, args, &kw_args);
    int err = 0;
    mp_off_t off = mp_stream_seek(f, (mp_off_t)job->offset, MP_SEEK_SET, &err);
    if (off < 0 || err != 0) {
        mp_stream_close(f);
        nlr_pop();
        return;
    }
    uint32_t want = fsize - job->offset;
    if (want > RPC_FILE_CHUNK) want = RPC_FILE_CHUNK;
    if (want > RPC_JOB_DATA) want = RPC_JOB_DATA;
    const mp_stream_p_t *sp = mp_get_stream(f);
    int rerr = 0;
    mp_uint_t got = sp->read(f, job->data, want, &rerr);
    mp_stream_close(f);
    if (got == MP_STREAM_ERROR) {
        nlr_pop();
        return;
    }
    job->data_len = (uint32_t)got;
    job->ok = 1;
    nlr_pop();
}

static void job_do_ws_data(rpc_job_t *job) {
    job->ok = 0;
    mp_obj_t globals = MP_STATE_VM(rpc_globals);
    if (globals == MP_OBJ_NULL) {
        return;
    }
    mp_obj_t handler = dict_get_qstr(globals, MP_QSTR_ws_handler);
    if (handler == MP_OBJ_NULL || handler == mp_const_none) {
        return;
    }
    nlr_buf_t nlr;
    if (nlr_push(&nlr) == 0) {
        mp_obj_t data = mp_obj_new_bytes((const byte *)job->data, job->data_len);
        mp_call_function_1(handler, data);
        nlr_pop();
    }
    /* handled even if the handler raised: do not echo */
    job->ok = 1;
}

static void rpc_job_cb(mp_sched_node_t *node) {
    rpc_job_t *job = (rpc_job_t *)((char *)node - offsetof(rpc_job_t, sched));
    if (job->state != JOB_PENDING) {
        return;
    }
    job->state = JOB_RUNNING;
    switch (job->kind) {
        case JOB_HTTP_RPC:
            job_do_http_rpc(job);
            break;
        case JOB_MQTT_RPC:
            job_do_mqtt_rpc(job);
            break;
        case JOB_FILE_READ:
            job_do_file_read(job);
            break;
        case JOB_WS_DATA:
            job_do_ws_data(job);
            break;
        default:
            break;
    }
    {
        gc_info_t info;
        gc_info(&info);
        stat_update_free((uint32_t)info.free);
    }
    job->state = JOB_DONE;
}

/* ------------------------------------------------------------------------- */
/* WebSocket frame send                                                       */
/* ------------------------------------------------------------------------- */

static int ws_send_frame_fd(int fd, uint8_t opcode, const uint8_t *data, size_t len) {
    uint8_t hdr[10];
    size_t hlen = 2;
    hdr[0] = (uint8_t)(0x80 | (opcode & 0x0f));
    if (len < 126) {
        hdr[1] = (uint8_t)len;
    } else if (len <= 0xffff) {
        hdr[1] = 126;
        hdr[2] = (uint8_t)(len >> 8);
        hdr[3] = (uint8_t)(len & 0xff);
        hlen = 4;
    } else {
        hdr[1] = 127;
        for (int i = 0; i < 8; i++) {
            hdr[2 + i] = (uint8_t)((uint64_t)len >> (56 - i * 8));
        }
        hlen = 10;
    }
    if (sock_send_all(fd, hdr, hlen, 500) != 0) {
        return -1;
    }
    if (len > 0 && sock_send_all(fd, data, len, 500) != 0) {
        return -1;
    }
    return 0;
}

static void ws_close_conn_locked(int idx) {
    rpc_conn_t *c = &g_conns[idx];
    if (c->fd >= 0) {
        close(c->fd);
        c->fd = -1;
    }
    c->mode = CONN_FREE;
    c->ws_wait_job = 0;
    c->ws_job = -1;
    if (g_ws_owner == idx) {
        g_ws_owner = -1;
    }
}

/* ------------------------------------------------------------------------- */
/* HTTP response helpers                                                      */
/* ------------------------------------------------------------------------- */

static void http_send_headers(int fd, int code, const char *reason, const char *ctype,
    size_t clen, int head_only) {
    char hdr[384];
    int n = snprintf(hdr, sizeof(hdr),
        "HTTP/1.1 %d %s\r\n"
        "Content-Type: %s\r\n"
        "Content-Length: %u\r\n"
        "Access-Control-Allow-Origin: *\r\n"
        "Access-Control-Allow-Headers: *\r\n"
        "Access-Control-Allow-Methods: GET, OPTIONS\r\n"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n"
        "\r\n",
        code, reason, ctype, (unsigned)clen);
    if (n > 0) {
        sock_send_all(fd, hdr, (size_t)n, 1000);
    }
    (void)head_only;
}

static void http_send_text(int fd, int code, const char *reason, const char *ctype,
    const char *body, size_t len, int head_only) {
    http_send_headers(fd, code, reason, ctype, len, head_only);
    if (!head_only && len > 0) {
        sock_send_all(fd, body, len, 1000);
    }
}

static void http_send_204(int fd) {
    static const char resp[] =
        "HTTP/1.1 204 No Content\r\n"
        "Access-Control-Allow-Origin: *\r\n"
        "Access-Control-Allow-Headers: *\r\n"
        "Access-Control-Allow-Methods: GET, OPTIONS\r\n"
        "Content-Length: 0\r\n"
        "Connection: close\r\n"
        "\r\n";
    sock_send_all(fd, resp, sizeof(resp) - 1, 1000);
}

/* ------------------------------------------------------------------------- */
/* MQTT protocol helpers                                                      */
/* ------------------------------------------------------------------------- */

static size_t mqtt_put_varint(uint8_t *buf, uint32_t v) {
    size_t o = 0;
    do {
        uint8_t b = (uint8_t)(v & 0x7f);
        v >>= 7;
        if (v) {
            b |= 0x80;
        }
        buf[o++] = b;
    } while (v);
    return o;
}

static int mqtt_send_packet(int fd, const uint8_t *buf, size_t len) {
    if (fd < 0) return -1;
    return sock_send_all(fd, buf, len, 1000);
}

static int mqtt_send_connect(int bi) {
    rpc_broker_t *b = &g_brokers[bi];
    const char *cid = g_cfg.client_id;
    size_t cl = strlen(cid);
    if (cl > 30) cl = 30;
    uint32_t rem = 10 + (2 + cl);
    uint8_t *buf = g_mq_tx;
    size_t pos = 0;
    buf[pos++] = 0x10;
    pos += mqtt_put_varint(buf + pos, rem);
    buf[pos++] = 0x00; buf[pos++] = 0x04;
    memcpy(buf + pos, "MQTT", 4); pos += 4;
    buf[pos++] = 0x04;            /* protocol level 3.1.1 */
    buf[pos++] = 0x02;            /* clean session */
    buf[pos++] = 0x00; buf[pos++] = 60; /* keepalive 60s */
    buf[pos++] = (uint8_t)(cl >> 8); buf[pos++] = (uint8_t)(cl & 0xff);
    memcpy(buf + pos, cid, cl); pos += cl;
    b->last_tx = now_ms();
    return mqtt_send_packet(b->fd, buf, pos);
}

static int mqtt_send_subscribe(int bi) {
    rpc_broker_t *b = &g_brokers[bi];
    size_t tl = strlen(g_cfg.topic);
    if (tl > 150) tl = 150;
    uint32_t rem = 2 + 2 + (uint32_t)tl + 1;
    uint8_t *buf = g_mq_tx;
    size_t pos = 0;
    buf[pos++] = 0x82;
    pos += mqtt_put_varint(buf + pos, rem);
    buf[pos++] = 0x00; buf[pos++] = 0x01; /* packet id 1 */
    buf[pos++] = (uint8_t)(tl >> 8); buf[pos++] = (uint8_t)(tl & 0xff);
    memcpy(buf + pos, g_cfg.topic, tl); pos += tl;
    buf[pos++] = 0x00; /* QoS 0 */
    b->last_tx = now_ms();
    return mqtt_send_packet(b->fd, buf, pos);
}

static int mqtt_send_pingreq(int bi) {
    rpc_broker_t *b = &g_brokers[bi];
    uint8_t pkt[2] = {0xC0, 0x00};
    b->last_tx = now_ms();
    return mqtt_send_packet(b->fd, pkt, 2);
}

static int mqtt_send_puback(int bi, uint16_t pid) {
    rpc_broker_t *b = &g_brokers[bi];
    uint8_t pkt[4] = {0x40, 0x02, (uint8_t)(pid >> 8), (uint8_t)(pid & 0xff)};
    return mqtt_send_packet(b->fd, pkt, 4);
}

/* MQTT PUBLISH 整包已在 job->data 中拼好，这里只做一次 send。 */
static int mqtt_send_publish(int bi, const uint8_t *pkt, size_t len) {
    rpc_broker_t *b = &g_brokers[bi];
    b->last_tx = now_ms();
    return sock_send_all(b->fd, pkt, len, 1000) == 0 ? 0 : -1;
}

static void mqtt_broker_close(int bi) {
    rpc_broker_t *b = &g_brokers[bi];
    if (b->fd >= 0) {
        close(b->fd);
        b->fd = -1;
    }
    b->state = MQ_DOWN;
    b->hs_len = 0;
    b->hs_need = 0;
    b->ping_pending = 0;
    if (g_mq_owner == bi) {
        g_mq_owner = -1;
    }
}

static void mqtt_broker_fail(int bi) {
    rpc_broker_t *b = &g_brokers[bi];
    mqtt_broker_close(bi);
    uint32_t backoff = b->backoff ? b->backoff : 1000;
    if (backoff < 1000) backoff = 1000;
    b->next_retry = now_ms() + backoff;
    backoff *= 2;
    if (backoff > 30000) backoff = 30000;
    b->backoff = backoff;
}

static void mqtt_broker_start(int bi) {
    rpc_broker_t *b = &g_brokers[bi];
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(b->port);
    if (b->ip_be != 0) {
        addr.sin_addr.s_addr = b->ip_be;
    } else {
        char portstr[8];
        snprintf(portstr, sizeof(portstr), "%u", (unsigned)b->port);
        struct addrinfo hints;
        memset(&hints, 0, sizeof(hints));
        hints.ai_family = AF_INET;
        hints.ai_socktype = SOCK_STREAM;
        struct addrinfo *res = NULL;
        int r = getaddrinfo(b->host, portstr, &hints, &res);
        if (r != 0 || res == NULL) {
            mqtt_broker_fail(bi);
            return;
        }
        const struct sockaddr_in *sa = (const struct sockaddr_in *)res->ai_addr;
        addr.sin_addr.s_addr = sa->sin_addr.s_addr;
        b->ip_be = addr.sin_addr.s_addr;
        freeaddrinfo(res);
    }
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) {
        mqtt_broker_fail(bi);
        return;
    }
    set_nonblocking(fd);
    b->fd = fd;
    int cr = connect(fd, (struct sockaddr *)&addr, sizeof(addr));
    if (cr == 0) {
        b->state = MQ_CONNECTING;
        b->deadline = now_ms() + 5000;
        b->hs_len = 0;
        b->hs_need = 4;
        if (mqtt_send_connect(bi) != 0) {
            mqtt_broker_fail(bi);
            return;
        }
        b->state = MQ_WAIT_CONNACK;
    } else if (errno == EINPROGRESS) {
        b->state = MQ_CONNECTING;
        b->deadline = now_ms() + 5000;
    } else {
        mqtt_broker_fail(bi);
    }
}

/* ------------------------------------------------------------------------- */
/* Network task: job completion handling                                      */
/* ------------------------------------------------------------------------- */

static void http_finish_conn(int idx) {
    rpc_conn_t *c = &g_conns[idx];
    if (c->fd >= 0) {
        close(c->fd);
        c->fd = -1;
    }
    c->mode = CONN_FREE;
    if (g_http_conn == idx) {
        g_http_conn = -1;
    }
}

static void handle_done_jobs(void) {
    for (int i = 0; i < RPC_MAX_JOBS; i++) {
        rpc_job_t *job = &g_jobs[i];
        if (job->state != JOB_DONE) {
            continue;
        }
        if (job->kind == JOB_HTTP_RPC) {
            int ci = job->conn;
            if (ci >= 0 && ci < RPC_MAX_CONN && g_conns[ci].mode == CONN_HTTP) {
                int fd = g_conns[ci].fd;
                http_send_text(fd, 200, "OK", "text/plain; charset=utf-8",
                    job->data, job->data_len, 0);
                http_finish_conn(ci);
            }
            job_free(i);
        } else if (job->kind == JOB_MQTT_RPC) {
            if (!job->dup && job->data_len > 0 && job->aux[0]) {
                for (int bi = 0; bi < RPC_MAX_BROKERS; bi++) {
                    if (g_brokers[bi].state == MQ_READY) {
                        if (mqtt_send_publish(bi,
                                (const uint8_t *)job->data, job->data_len) != 0) {
                            mqtt_broker_fail(bi);
                        }
                    }
                }
            }
            job_free(i);
        } else if (job->kind == JOB_FILE_READ) {
            int ci = job->conn;
            if (ci < 0 || ci >= RPC_MAX_CONN || g_conns[ci].mode != CONN_HTTP) {
                job_free(i);
                continue;
            }
            int fd = g_conns[ci].fd;
            if (job->offset == 0) {
                if (!job->ok) {
                    char body[256];
                    int n = snprintf(body, sizeof(body),
                        "<meta charset='utf-8'><h3>404 Not Found</h3><p>%s</p>",
                        job->aux);
                    if (n < 0) n = 0;
                    if ((size_t)n >= sizeof(body)) n = (int)sizeof(body) - 1;
                    http_send_text(fd, 404, "Not Found", "text/html; charset=utf-8",
                        body, (size_t)n, job->head_only);
                    http_finish_conn(ci);
                    job_free(i);
                    continue;
                }
                http_send_headers(fd, 200, "OK", ctype_for_path(job->aux),
                    job->file_size, job->head_only);
                if (job->head_only) {
                    http_finish_conn(ci);
                    job_free(i);
                    continue;
                }
                if (job->data_len > 0) {
                    if (sock_send_all(fd, job->data, job->data_len, 1000) != 0) {
                        http_finish_conn(ci);
                        job_free(i);
                        continue;
                    }
                }
                uint32_t next = job->data_len;
                if (next >= job->file_size) {
                    http_finish_conn(ci);
                    job_free(i);
                } else {
                    job->offset = next;
                    job->state = JOB_FILLING;
                    job->ok = 0;
                    job->data_len = 0;
                    job_schedule(i);
                }
            } else {
                if (!job->ok) {
                    http_finish_conn(ci);
                    job_free(i);
                    continue;
                }
                if (job->data_len > 0) {
                    if (sock_send_all(fd, job->data, job->data_len, 1000) != 0) {
                        http_finish_conn(ci);
                        job_free(i);
                        continue;
                    }
                }
                uint32_t next = job->offset + job->data_len;
                if (job->data_len == 0 || next >= job->file_size) {
                    http_finish_conn(ci);
                    job_free(i);
                } else {
                    job->offset = next;
                    job->state = JOB_FILLING;
                    job->ok = 0;
                    job->data_len = 0;
                    job_schedule(i);
                }
            }
        } else if (job->kind == JOB_WS_DATA) {
            int ci = job->conn;
            if (ci >= 0 && ci < RPC_MAX_CONN && g_conns[ci].mode == CONN_WS) {
                if (!job->ok) {
                    mtx_lock();
                    if (g_conns[ci].mode == CONN_WS && g_conns[ci].fd >= 0) {
                        if (ws_send_frame_fd(g_conns[ci].fd, job->opcode,
                                (const uint8_t *)job->data, job->data_len) != 0) {
                            ws_close_conn_locked(ci);
                        }
                    }
                    mtx_unlock();
                }
                g_conns[ci].ws_wait_job = 0;
                g_conns[ci].ws_job = -1;
            }
            job_free(i);
        } else {
            job_free(i);
        }
    }
}

/* ------------------------------------------------------------------------- */
/* Network task: HTTP request processing                                      */
/* ------------------------------------------------------------------------- */

/* find header value (case-insensitive) starting at hdr_start, returns length or 0 */
static size_t find_header(const char *hdr_start, const char *name, char *out, size_t cap) {
    size_t nl = strlen(name);
    const char *p = hdr_start;
    const char *end = hdr_start + strlen(hdr_start);
    while (p < end) {
        const char *line = p;
        while (p < end && *p != '\n') p++;
        size_t ll = (size_t)(p - line);
        if (ll > 0 && line[ll - 1] == '\r') ll--;
        if (ll > nl && (line[nl] == ':') && strncasecmp(line, name, nl) == 0) {
            const char *v = line + nl + 1;
            const char *ve = line + ll;
            while (v < ve && (*v == ' ' || *v == '\t')) v++;
            size_t vl = (size_t)(ve - v);
            if (vl >= cap) vl = cap - 1;
            memcpy(out, v, vl);
            out[vl] = 0;
            return vl;
        }
        if (p < end) p++;
    }
    return 0;
}

static void http_handle_request(void) {
    int ci = g_http_conn;
    rpc_conn_t *c = &g_conns[ci];
    char *line = g_http_buf;
    /* headers start after the request line; compute before request line is split */
    char *hdr_start = strchr(line, '\n');
    hdr_start = hdr_start ? hdr_start + 1 : line + strlen(line);
    /* parse request line */
    char *sp1 = strchr(line, ' ');
    if (!sp1) {
        http_send_text(c->fd, 400, "Bad Request", "text/plain; charset=utf-8", "bad request", 11, 0);
        http_finish_conn(ci);
        return;
    }
    *sp1 = 0;
    char *method = line;
    char *target = sp1 + 1;
    char *sp2 = strchr(target, ' ');
    if (sp2) *sp2 = 0;

    if (strcmp(method, "OPTIONS") == 0) {
        http_send_204(c->fd);
        http_finish_conn(ci);
        return;
    }

    int is_head = (strcmp(method, "HEAD") == 0);
    if (strcmp(method, "GET") != 0 && !is_head) {
        http_send_text(c->fd, 405, "Method Not Allowed", "text/plain; charset=utf-8",
            "method not allowed", 18, 0);
        http_finish_conn(ci);
        return;
    }

    /* strip query string for static files, but keep it for RPC? rpc uses full path */
    if (strcmp(target, "/token") == 0) {
        const char *body = "{\"token\": \"\"}";
        http_send_text(c->fd, 200, "OK", "application/json; charset=utf-8",
            body, strlen(body), is_head);
        http_finish_conn(ci);
        return;
    }

    if (strcmp(target, "/ws") == 0) {
        char key[128];
        size_t kl = find_header(hdr_start, "Sec-WebSocket-Key", key, sizeof(key));
        if (kl == 0) {
            http_send_text(c->fd, 400, "Bad Request", "text/plain; charset=utf-8",
                "missing websocket key", 21, 0);
            http_finish_conn(ci);
            return;
        }
        char accept[40];
        if (ws_make_accept(key, accept, sizeof(accept)) != 0) {
            http_send_text(c->fd, 500, "Internal Server Error", "text/plain; charset=utf-8",
                "ws error", 8, 0);
            http_finish_conn(ci);
            return;
        }
        char hdr[256];
        int n = snprintf(hdr, sizeof(hdr),
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Accept: %s\r\n"
            "\r\n", accept);
        if (n > 0) {
            sock_send_all(c->fd, hdr, (size_t)n, 1000);
        }
        mtx_lock();
        c->mode = CONN_WS;
        c->ws_wait_job = 0;
        c->ws_job = -1;
        c->buf_len = 0;
        g_http_conn = -1;
        mtx_unlock();
        return;
    }

    const char *rpc_code = NULL;
    {
        char prefix[sizeof(g_rpc_key) + 2];
        prefix[0] = '/';
        size_t kl = strlen(g_rpc_key);
        if (kl == 0 || kl >= sizeof(g_rpc_key)) {
            kl = 1;
            prefix[1] = '-';
        } else {
            memcpy(prefix + 1, g_rpc_key, kl);
        }
        prefix[1 + kl] = 0;
        size_t plen = 1 + kl;
        if (strncmp(target, prefix, plen) == 0) {
            rpc_code = target + plen;
            if (*rpc_code == '/') {
                rpc_code++;
            }
        }
    }
    if (rpc_code != NULL) {
        int ji = job_alloc(JOB_HTTP_RPC);
        if (ji < 0) {
            http_send_text(c->fd, 503, "Service Unavailable", "text/plain; charset=utf-8",
                "busy", 4, 0);
            http_finish_conn(ci);
            return;
        }
        rpc_job_t *job = &g_jobs[ji];
        url_decode(rpc_code, strlen(rpc_code), job->data, RPC_JOB_DATA);
        /* empty code -> r=stat(), same as rpc */
        bool all_ws = true;
        for (const char *p = job->data; *p; p++) {
            if (*p != ' ' && *p != '\t' && *p != '\r' && *p != '\n') {
                all_ws = false;
                break;
            }
        }
        if (all_ws) {
            strcpy(job->data, "r=stat()");
        }
        job->conn = (int8_t)ci;
        job->head_only = (uint8_t)is_head;
        c->http_state = HTTP_ST_WAIT_JOB;
        job_schedule(ji);
        return;
    }

    /* static file */
    char path[RPC_JOB_AUX];
    if (strcmp(target, "/") == 0) {
        strcpy(path, "/index.html");
    } else {
        url_decode(target, strlen(target), path, sizeof(path));
    }
    if (strstr(path, "..")) {
        http_send_text(c->fd, 404, "Not Found", "text/plain; charset=utf-8",
            "not found", 9, is_head);
        http_finish_conn(ci);
        return;
    }
    int ji = job_alloc(JOB_FILE_READ);
    if (ji < 0) {
        http_send_text(c->fd, 503, "Service Unavailable", "text/plain; charset=utf-8",
            "busy", 4, is_head);
        http_finish_conn(ci);
        return;
    }
    rpc_job_t *job = &g_jobs[ji];
    strncpy(job->aux, path, sizeof(job->aux) - 1);
    job->aux[sizeof(job->aux) - 1] = 0;
    job->offset = 0;
    job->conn = (int8_t)ci;
    job->head_only = (uint8_t)is_head;
    c->http_state = HTTP_ST_WAIT_JOB;
    job_schedule(ji);
}

static void http_poll(void) {
    /* accept a new HTTP connection when none is active */
    if (g_http_conn < 0 && g_listen_fd >= 0) {
        int slot = -1;
        for (int i = 0; i < RPC_MAX_CONN; i++) {
            if (g_conns[i].mode == CONN_FREE) {
                slot = i;
                break;
            }
        }
        if (slot >= 0) {
            int fd = accept(g_listen_fd, NULL, NULL);
            if (fd >= 0) {
                set_nonblocking(fd);
                rpc_conn_t *c = &g_conns[slot];
                memset(c, 0, sizeof(*c));
                c->fd = fd;
                c->mode = CONN_HTTP;
                c->http_state = HTTP_ST_READ;
                c->ws_job = -1;
                c->t0 = now_ms();
                c->deadline = c->t0 + 5000;
                c->buf_len = 0;
                g_http_conn = slot;
            }
        }
    }
    int ci = g_http_conn;
    if (ci < 0) {
        return;
    }
    rpc_conn_t *c = &g_conns[ci];
    if (c->mode != CONN_HTTP || c->fd < 0) {
        g_http_conn = -1;
        return;
    }
    if (c->http_state == HTTP_ST_WAIT_JOB) {
        return;
    }
    /* read request bytes into shared buffer */
    if (c->buf_len < RPC_HTTP_BUF_SIZE - 1) {
        int n = recv(c->fd, g_http_buf + c->buf_len, RPC_HTTP_BUF_SIZE - 1 - c->buf_len, 0);
        if (n > 0) {
            c->buf_len += (uint16_t)n;
            g_http_buf[c->buf_len] = 0;
        } else if (n == 0) {
            http_finish_conn(ci);
            return;
        } else if (errno != EAGAIN && errno != EWOULDBLOCK) {
            http_finish_conn(ci);
            return;
        }
    }
    uint32_t now = now_ms();
    if (c->buf_len == 0 && now - c->t0 > 3000) {
        http_finish_conn(ci);
        return;
    }
    if (now > c->deadline) {
        http_finish_conn(ci);
        return;
    }
    if (c->buf_len == 0) {
        return;
    }
    /* look for end of headers */
    bool done = false;
    for (uint16_t i = 0; i + 3 < c->buf_len; i++) {
        if (g_http_buf[i] == '\r' && g_http_buf[i + 1] == '\n'
            && g_http_buf[i + 2] == '\r' && g_http_buf[i + 3] == '\n') {
            g_http_buf[i] = 0;
            done = true;
            break;
        }
    }
    if (!done) {
        for (uint16_t i = 0; i + 1 < c->buf_len; i++) {
            if (g_http_buf[i] == '\n' && g_http_buf[i + 1] == '\n') {
                g_http_buf[i] = 0;
                done = true;
                break;
            }
        }
    }
    if (!done) {
        if (c->buf_len >= RPC_HTTP_BUF_SIZE - 1) {
            http_send_text(c->fd, 414, "URI Too Long", "text/plain; charset=utf-8",
                "uri too long", 12, 0);
            http_finish_conn(ci);
        }
        return;
    }
    http_handle_request();
}

/* ------------------------------------------------------------------------- */
/* Network task: WebSocket frame processing                                   */
/* ------------------------------------------------------------------------- */

static void ws_send_close(int fd, uint16_t code) {
    uint8_t payload[2] = {(uint8_t)(code >> 8), (uint8_t)(code & 0xff)};
    ws_send_frame_fd(fd, 8, payload, 2);
}

/* WebSocket frame state:
 *   stage 0: reading 2-byte base header
 *   stage 1: reading extended length (2 or 8 bytes)
 *   stage 2: reading 4-byte mask
 *   stage 3: reading payload
 */
static void ws_close_owner(int ci) {
    mtx_lock();
    ws_close_conn_locked(ci);
    mtx_unlock();
    g_ws_owner = -1;
}

static void ws_process_frame(int ci) {
    rpc_conn_t *c = &g_conns[ci];
    uint8_t op = g_ws_opcode;
    uint16_t plen = g_ws_need;
    if (op == 8) { /* close */
        mtx_lock();
        if (c->mode == CONN_WS && c->fd >= 0) {
            ws_send_frame_fd(c->fd, 8, g_ws_buf, plen);
        }
        ws_close_conn_locked(ci);
        mtx_unlock();
        g_ws_owner = -1;
    } else if (op == 9) { /* ping */
        mtx_lock();
        if (c->mode == CONN_WS && c->fd >= 0) {
            if (ws_send_frame_fd(c->fd, 10, g_ws_buf, plen) != 0) {
                ws_close_conn_locked(ci);
            }
        }
        mtx_unlock();
        g_ws_owner = -1;
    } else if (op == 1 || op == 2) {
        int ji = job_alloc(JOB_WS_DATA);
        if (ji >= 0) {
            rpc_job_t *job = &g_jobs[ji];
            memcpy(job->data, g_ws_buf, plen);
            job->data_len = plen;
            job->opcode = op;
            job->conn = (int8_t)ci;
            c->ws_wait_job = 1;
            c->ws_job = (int8_t)ji;
            g_ws_owner = -1;
            job_schedule(ji);
        } else {
            g_ws_owner = -1;
        }
    } else {
        g_ws_owner = -1;
    }
}

static void ws_poll(fd_set *rfds) {
    if (g_ws_owner < 0) {
        for (int i = 0; i < RPC_MAX_CONN; i++) {
            rpc_conn_t *c = &g_conns[i];
            if (c->mode == CONN_WS && c->fd >= 0 && !c->ws_wait_job
                && FD_ISSET(c->fd, rfds)) {
                g_ws_owner = i;
                g_ws_hdr_pos = 0;
                g_ws_stage = 0;
                g_ws_pos = 0;
                g_ws_need = 0;
                g_ws_deadline = now_ms() + 5000;
                break;
            }
        }
        if (g_ws_owner < 0) {
            return;
        }
    }
    int ci = g_ws_owner;
    rpc_conn_t *c = &g_conns[ci];
    if (c->mode != CONN_WS || c->fd < 0) {
        g_ws_owner = -1;
        return;
    }
    if (now_ms() > g_ws_deadline) {
        ws_close_owner(ci);
        return;
    }
    for (;;) {
        if (g_ws_stage == 0) {
            int n = recv(c->fd, g_ws_hdr + g_ws_hdr_pos, 2 - g_ws_hdr_pos, 0);
            if (n > 0) {
                g_ws_hdr_pos += (uint8_t)n;
                if (g_ws_hdr_pos < 2) {
                    return;
                }
                g_ws_opcode = g_ws_hdr[0] & 0x0f;
                uint8_t plen7 = g_ws_hdr[1] & 0x7f;
                uint8_t masked = (g_ws_hdr[1] & 0x80) != 0;
                g_ws_mask[0] = g_ws_mask[1] = g_ws_mask[2] = g_ws_mask[3] = 0;
                g_ws_hdr_pos = 0;
                if (plen7 < 126) {
                    g_ws_need = plen7;
                    g_ws_stage = masked ? 2 : 3;
                    g_ws_pos = 0;
                } else if (plen7 == 126) {
                    g_ws_hdr[7] = masked; /* stash mask flag */
                    g_ws_hdr_pos = 0;
                    g_ws_stage = 1;
                    g_ws_need = 0;
                } else {
                    mtx_lock();
                    ws_send_close(c->fd, 1009);
                    ws_close_conn_locked(ci);
                    mtx_unlock();
                    g_ws_owner = -1;
                    return;
                }
                g_ws_deadline = now_ms() + 5000;
                continue;
            } else if (n == 0) {
                ws_close_owner(ci);
                return;
            } else if (errno == EAGAIN || errno == EWOULDBLOCK) {
                return;
            } else {
                ws_close_owner(ci);
                return;
            }
        } else if (g_ws_stage == 1) {
            int n = recv(c->fd, g_ws_hdr + g_ws_hdr_pos, 2 - g_ws_hdr_pos, 0);
            if (n > 0) {
                g_ws_hdr_pos += (uint8_t)n;
                if (g_ws_hdr_pos < 2) {
                    return;
                }
                uint32_t len = ((uint32_t)g_ws_hdr[0] << 8) | g_ws_hdr[1];
                if (len > RPC_WS_BUF_SIZE) {
                    mtx_lock();
                    ws_send_close(c->fd, 1009);
                    ws_close_conn_locked(ci);
                    mtx_unlock();
                    g_ws_owner = -1;
                    return;
                }
                uint8_t masked = g_ws_hdr[7];
                g_ws_need = (uint16_t)len;
                g_ws_stage = masked ? 2 : 3;
                g_ws_pos = 0;
                g_ws_deadline = now_ms() + 5000;
                continue;
            } else if (n == 0) {
                ws_close_owner(ci);
                return;
            } else if (errno == EAGAIN || errno == EWOULDBLOCK) {
                return;
            } else {
                ws_close_owner(ci);
                return;
            }
        } else if (g_ws_stage == 2) {
            int n = recv(c->fd, g_ws_mask + g_ws_hdr_pos, 4 - g_ws_hdr_pos, 0);
            if (n > 0) {
                g_ws_hdr_pos += (uint8_t)n;
                if (g_ws_hdr_pos < 4) {
                    return;
                }
                g_ws_hdr_pos = 0;
                g_ws_stage = 3;
                g_ws_pos = 0;
                g_ws_deadline = now_ms() + 5000;
                continue;
            } else if (n == 0) {
                ws_close_owner(ci);
                return;
            } else if (errno == EAGAIN || errno == EWOULDBLOCK) {
                return;
            } else {
                ws_close_owner(ci);
                return;
            }
        } else if (g_ws_stage == 3) {
            if (g_ws_pos < g_ws_need) {
                int n = recv(c->fd, g_ws_buf + g_ws_pos, g_ws_need - g_ws_pos, 0);
                if (n > 0) {
                    g_ws_pos += (uint16_t)n;
                    if (g_ws_pos < g_ws_need) {
                        return;
                    }
                } else if (n == 0) {
                    ws_close_owner(ci);
                    return;
                } else if (errno == EAGAIN || errno == EWOULDBLOCK) {
                    return;
                } else {
                    ws_close_owner(ci);
                    return;
                }
            }
            for (uint16_t i = 0; i < g_ws_need; i++) {
                g_ws_buf[i] ^= g_ws_mask[i & 3];
            }
            ws_process_frame(ci);
            return;
        }
    }
}

/* ------------------------------------------------------------------------- */
/* Network task: MQTT packet parser                                           */
/* ------------------------------------------------------------------------- */

static void mq_parser_reset(void) {
    g_mq_stage = MQ_P_HDR1;
    g_mq_rem = 0;
    g_mq_rem_mult = 1;
    g_mq_pos = 0;
    g_mq_payload_len = 0;
    g_mq_job = -1;
}

static void mq_complete_packet(int bi) {
    rpc_broker_t *b = &g_brokers[bi];
    if (g_mq_type == 3) { /* PUBLISH */
        if (g_mq_job >= 0) {
            rpc_job_t *job = &g_jobs[g_mq_job];
            job->data[job->data_len] = 0;
            job->broker = (int8_t)bi;
            job->aux[0] = 0;
            job_schedule(g_mq_job);
            g_mq_job = -1;
        }
        if (g_mq_qos == 1) {
            mqtt_send_puback(bi, g_mq_pktid);
        }
    } else if (g_mq_type == 13) { /* PINGRESP */
        b->ping_pending = 0;
    }
    mq_parser_reset();
}

static void mq_parser_feed(int bi, const uint8_t *data, size_t len) {
    size_t i = 0;
    while (i < len) {
        uint8_t b = data[i++];
        switch (g_mq_stage) {
            case MQ_P_HDR1:
                g_mq_type = b >> 4;
                g_mq_flags = b & 0x0f;
                g_mq_qos = (g_mq_flags >> 1) & 3;
                g_mq_rem = 0;
                g_mq_rem_mult = 1;
                g_mq_stage = MQ_P_REMLEN;
                break;
            case MQ_P_REMLEN:
                g_mq_rem += (uint32_t)(b & 0x7f) * g_mq_rem_mult;
                g_mq_rem_mult *= 128;
                if (b & 0x80) {
                    break;
                }
                if (g_mq_rem == 0) {
                    mq_complete_packet(bi);
                    break;
                }
                if (g_mq_type == 3) {
                    g_mq_stage = MQ_P_TOPICLEN;
                    g_mq_pos = 0;
                } else {
                    g_mq_pos = 0;
                    g_mq_stage = MQ_P_DISCARD;
                }
                break;
            case MQ_P_TOPICLEN: {
                if (g_mq_pos == 0) {
                    g_mq_topic_len = (uint16_t)b << 8;
                    g_mq_pos = 1;
                } else {
                    g_mq_topic_len |= b;
                    g_mq_pos = 0;
                    if ((uint32_t)g_mq_topic_len + 2 > g_mq_rem) {
                        g_mq_pos = 0;
                        g_mq_stage = MQ_P_DISCARD;
                        g_mq_rem = 0;
                        mq_complete_packet(bi);
                        break;
                    }
                    g_mq_stage = MQ_P_TOPIC;
                }
                break;
            }
            case MQ_P_TOPIC:
                if (++g_mq_pos >= g_mq_topic_len) {
                    uint32_t left = g_mq_rem - 2 - g_mq_topic_len;
                    if (g_mq_qos > 0) {
                        g_mq_pos = 0;
                        g_mq_stage = MQ_P_PKTID;
                    } else {
                        g_mq_payload_len = left;
                        g_mq_job = -1;
                        if (g_mq_payload_len == 0) {
                            mq_complete_packet(bi);
                        } else if (g_mq_payload_len >= RPC_JOB_DATA) {
                            g_mq_pos = 0;
                            g_mq_stage = MQ_P_DISCARD;
                            g_mq_rem = g_mq_payload_len;
                        } else {
                            int ji = job_alloc(JOB_MQTT_RPC);
                            if (ji >= 0) {
                                g_mq_job = (int8_t)ji;
                                g_jobs[ji].data_len = 0;
                            } else {
                                g_mq_pos = 0;
                                g_mq_stage = MQ_P_DISCARD;
                                g_mq_rem = g_mq_payload_len;
                            }
                            g_mq_pos = 0;
                            if (g_mq_stage != MQ_P_DISCARD) {
                                g_mq_stage = MQ_P_PAYLOAD;
                            }
                        }
                    }
                }
                break;
            case MQ_P_PKTID:
                if (g_mq_pos == 0) {
                    g_mq_pktid = (uint16_t)b << 8;
                    g_mq_pos = 1;
                } else {
                    g_mq_pktid |= b;
                    g_mq_payload_len = g_mq_rem - 2 - g_mq_topic_len - 2;
                    g_mq_job = -1;
                    if (g_mq_payload_len == 0) {
                        mq_complete_packet(bi);
                    } else if (g_mq_payload_len >= RPC_JOB_DATA) {
                        g_mq_pos = 0;
                        g_mq_stage = MQ_P_DISCARD;
                        g_mq_rem = g_mq_payload_len;
                    } else {
                        int ji = job_alloc(JOB_MQTT_RPC);
                        if (ji >= 0) {
                            g_mq_job = (int8_t)ji;
                            g_jobs[ji].data_len = 0;
                            g_mq_pos = 0;
                            g_mq_stage = MQ_P_PAYLOAD;
                        } else {
                            g_mq_pos = 0;
                            g_mq_stage = MQ_P_DISCARD;
                            g_mq_rem = g_mq_payload_len;
                        }
                    }
                }
                break;
            case MQ_P_PAYLOAD: {
                rpc_job_t *job = &g_jobs[g_mq_job];
                uint32_t room = g_mq_payload_len - job->data_len;
                if (room > 0) {
                    /* consume one byte at a time is slow; but i is one byte here.
                     * Batch from remaining data buffer. */
                    size_t avail = len - i + 1;
                    if (avail > room) avail = room;
                    job->data[job->data_len++] = (char)b;
                    /* copy avail-1 additional bytes */
                    size_t extra = avail - 1;
                    if (extra > 0) {
                        memcpy(job->data + job->data_len, data + i, extra);
                        job->data_len += (uint32_t)extra;
                        i += extra;
                    }
                }
                if (job->data_len >= g_mq_payload_len) {
                    mq_complete_packet(bi);
                }
                break;
            }
            case MQ_P_DISCARD:
                if (++g_mq_pos >= g_mq_rem) {
                    mq_complete_packet(bi);
                }
                break;
            default:
                mq_parser_reset();
                break;
        }
    }
}

static void mqtt_handle_ready_read(int bi) {
    rpc_broker_t *b = &g_brokers[bi];
    if (g_mq_owner < 0) {
        g_mq_owner = bi;
        g_mq_io_len = 0;
        g_mq_io_pos = 0;
        mq_parser_reset();
    }
    if (g_mq_owner != bi) {
        return;
    }
    if (g_mq_io_pos >= g_mq_io_len) {
        int n = recv(b->fd, g_mq_io, sizeof(g_mq_io), 0);
        if (n > 0) {
            b->last_rx = now_ms();
            g_mq_io_len = (uint16_t)n;
            g_mq_io_pos = 0;
        } else if (n == 0) {
            mqtt_broker_fail(bi);
            return;
        } else if (errno != EAGAIN && errno != EWOULDBLOCK) {
            mqtt_broker_fail(bi);
            return;
        } else {
            return;
        }
    }
    while (g_mq_io_pos < g_mq_io_len) {
        size_t avail = g_mq_io_len - g_mq_io_pos;
        mq_parser_feed(bi, g_mq_io + g_mq_io_pos, avail);
        if (g_mq_owner != bi) {
            /* failed/reconnected during parse */
            return;
        }
        g_mq_io_pos = g_mq_io_len;
        if (g_mq_stage != MQ_P_HDR1) {
            /* partial packet: try to read more next iteration */
            int n = recv(b->fd, g_mq_io, sizeof(g_mq_io), 0);
            if (n > 0) {
                b->last_rx = now_ms();
                g_mq_io_len = (uint16_t)n;
                g_mq_io_pos = 0;
            } else if (n == 0) {
                mqtt_broker_fail(bi);
                return;
            } else if (errno != EAGAIN && errno != EWOULDBLOCK) {
                mqtt_broker_fail(bi);
                return;
            } else {
                return;
            }
        }
    }
    if (g_mq_owner == bi) {
        g_mq_owner = -1;
    }
}

static void mqtt_handshake_read(int bi) {
    rpc_broker_t *b = &g_brokers[bi];
    while (b->hs_len < b->hs_need) {
        int n = recv(b->fd, b->hs_buf + b->hs_len, b->hs_need - b->hs_len, 0);
        if (n > 0) {
            b->hs_len += (uint8_t)n;
            b->last_rx = now_ms();
        } else if (n == 0) {
            mqtt_broker_fail(bi);
            return;
        } else if (errno == EAGAIN || errno == EWOULDBLOCK) {
            return;
        } else {
            mqtt_broker_fail(bi);
            return;
        }
    }
    if (b->state == MQ_WAIT_CONNACK) {
        if (b->hs_buf[0] != 0x20 || b->hs_buf[1] != 0x02 || b->hs_buf[2] != 0x00 || b->hs_buf[3] != 0x00) {
            mqtt_broker_fail(bi);
            return;
        }
        b->hs_len = 0;
        b->hs_need = 5;
        b->deadline = now_ms() + 5000;
        b->state = MQ_WAIT_SUBACK;
        if (mqtt_send_subscribe(bi) != 0) {
            mqtt_broker_fail(bi);
        }
    } else if (b->state == MQ_WAIT_SUBACK) {
        if (b->hs_buf[0] != 0x90 || b->hs_buf[1] != 0x03 || b->hs_buf[4] > 2) {
            mqtt_broker_fail(bi);
            return;
        }
        b->state = MQ_READY;
        b->hs_len = 0;
        b->hs_need = 0;
        b->backoff = 1000;
        b->ping_pending = 0;
        b->last_tx = now_ms();
        b->last_rx = now_ms();
        g_mq_owner = -1;
        mq_parser_reset();
    }
}

static void mqtt_apply_config(void) {
    if (!g_cfg_pending) {
        return;
    }
    mtx_lock();
    if (!g_cfg_pending) {
        mtx_unlock();
        return;
    }
    g_cfg_pending = 0;
    int session_changed = strcmp(g_cfg_stage.topic, g_cfg.topic) != 0
        || strcmp(g_cfg_stage.client_id, g_cfg.client_id) != 0;
    int any_changed = 0;
    for (int i = 0; i < RPC_MAX_BROKERS; i++) {
        int same = (i < g_cfg_stage.nbrokers && i < g_cfg.nbrokers
            && g_cfg_stage.port[i] == g_cfg.port[i]
            && strcmp(g_cfg_stage.host[i], g_cfg.host[i]) == 0);
        if (same && !session_changed && g_brokers[i].host[0]
            && g_brokers[i].port == g_cfg_stage.port[i]) {
            /* 未变化的 broker 保留现有连接，动态加 broker 时不断线 */
            continue;
        }
        mqtt_broker_close(i);
        memset(&g_brokers[i], 0, sizeof(g_brokers[i]));
        g_brokers[i].fd = -1;
        g_brokers[i].backoff = 1000;
        g_brokers[i].next_retry = now_ms() + 100;
        if (i < g_cfg_stage.nbrokers) {
            strncpy(g_brokers[i].host, g_cfg_stage.host[i], sizeof(g_brokers[i].host) - 1);
            g_brokers[i].port = g_cfg_stage.port[i];
        }
        any_changed = 1;
    }
    g_cfg = g_cfg_stage;
    if (any_changed) {
        g_mq_owner = -1;
        mq_parser_reset();
    }
    g_mqtt_enabled = (g_cfg.nbrokers > 0 && g_cfg.topic[0] != 0);
    mtx_unlock();
}

static void mqtt_poll(fd_set *rfds, fd_set *wfds) {
    if (!g_mqtt_enabled) {
        return;
    }
    uint32_t now = now_ms();
    for (int bi = 0; bi < RPC_MAX_BROKERS; bi++) {
        rpc_broker_t *b = &g_brokers[bi];
        if (b->host[0] == 0) {
            continue;
        }
        if (b->state == MQ_DOWN) {
            if ((int32_t)(now - b->next_retry) >= 0) {
                mqtt_broker_start(bi);
            }
        } else if (b->state == MQ_CONNECTING) {
            if ((int32_t)(now - b->deadline) >= 0) {
                mqtt_broker_fail(bi);
                continue;
            }
            if (b->fd < 0 || !FD_ISSET(b->fd, wfds)) {
                continue;
            }
            int err = 0;
            socklen_t elen = sizeof(err);
            if (getsockopt(b->fd, SOL_SOCKET, SO_ERROR, &err, &elen) != 0 || err != 0) {
                mqtt_broker_fail(bi);
                continue;
            }
            /* connect completed */
            b->hs_len = 0;
            b->hs_need = 4;
            b->deadline = now + 5000;
            if (mqtt_send_connect(bi) != 0) {
                mqtt_broker_fail(bi);
                continue;
            }
            b->state = MQ_WAIT_CONNACK;
        } else if (b->state == MQ_WAIT_CONNACK || b->state == MQ_WAIT_SUBACK) {
            if ((int32_t)(now - b->deadline) >= 0) {
                mqtt_broker_fail(bi);
                continue;
            }
            if (b->fd >= 0 && FD_ISSET(b->fd, rfds)) {
                mqtt_handshake_read(bi);
            }
        } else if (b->state == MQ_READY) {
            if (b->ping_pending) {
                if ((int32_t)(now - b->ping_at) >= 30000) {
                    mqtt_broker_fail(bi);
                    continue;
                }
            } else if ((int32_t)(now - b->last_tx) >= 30000) {
                if (mqtt_send_pingreq(bi) != 0) {
                    mqtt_broker_fail(bi);
                    continue;
                }
                b->ping_pending = 1;
                b->ping_at = now;
            }
            if ((int32_t)(now - b->last_rx) >= 90000) {
                mqtt_broker_fail(bi);
                continue;
            }
            if (b->fd >= 0 && FD_ISSET(b->fd, rfds)
                && (g_mq_owner < 0 || g_mq_owner == bi)) {
                mqtt_handle_ready_read(bi);
            }
        }
    }
}

/* ------------------------------------------------------------------------- */
/* Network task main loop                                                     */
/* ------------------------------------------------------------------------- */

static void rpc_net_task(void *arg) {
    (void)arg;
    g_mtx = xSemaphoreCreateMutex();
    for (int i = 0; i < RPC_MAX_CONN; i++) {
        g_conns[i].fd = -1;
        g_conns[i].ws_job = -1;
    }
    for (int i = 0; i < RPC_MAX_BROKERS; i++) {
        g_brokers[i].fd = -1;
    }
    g_task_running = 1;

    while (!g_stop) {
        uint32_t now = now_ms();
        mqtt_apply_config();

        /* HTTP listener lifecycle: disabled or port changed -> close; retry bind every 1s on failure */
        if (!g_http_enabled || (g_listen_fd >= 0 && g_http_bound_port != g_port)) {
            if (g_listen_fd >= 0) {
                close(g_listen_fd);
                g_listen_fd = -1;
            }
            g_http_bound_port = 0;
            /* 已接入的 HTTP 连接继续把当前请求处理完，避免 config_set 改端口时丢回包 */
        }
        if (g_http_enabled && g_listen_fd < 0 && (int32_t)(now - g_http_next_bind) >= 0) {
            int fd = socket(AF_INET, SOCK_STREAM, 0);
            if (fd >= 0) {
                int one = 1;
                setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
                struct sockaddr_in sa;
                memset(&sa, 0, sizeof(sa));
                sa.sin_family = AF_INET;
                sa.sin_port = htons((uint16_t)g_port);
                sa.sin_addr.s_addr = htonl(INADDR_ANY);
                if (bind(fd, (struct sockaddr *)&sa, sizeof(sa)) == 0 && listen(fd, 4) == 0) {
                    set_nonblocking(fd);
                    g_listen_fd = fd;
                    g_http_bound_port = g_port;
                } else {
                    close(fd);
                    g_http_next_bind = now + 1000;
                }
            } else {
                g_http_next_bind = now + 1000;
            }
        }

        /* build select set */
        fd_set rfds, wfds;
        FD_ZERO(&rfds);
        FD_ZERO(&wfds);
        int maxfd = -1;
        if (g_listen_fd >= 0 && g_http_conn < 0) {
            FD_SET(g_listen_fd, &rfds);
            if (g_listen_fd > maxfd) maxfd = g_listen_fd;
        }
        if (g_http_conn >= 0) {
            int fd = g_conns[g_http_conn].fd;
            if (fd >= 0 && g_conns[g_http_conn].http_state == HTTP_ST_READ) {
                FD_SET(fd, &rfds);
                if (fd > maxfd) maxfd = fd;
            }
        }
        if (g_ws_owner >= 0) {
            int fd = g_conns[g_ws_owner].fd;
            if (fd >= 0) {
                FD_SET(fd, &rfds);
                if (fd > maxfd) maxfd = fd;
            }
        } else {
            for (int i = 0; i < RPC_MAX_CONN; i++) {
                rpc_conn_t *c = &g_conns[i];
                if (c->mode == CONN_WS && c->fd >= 0 && !c->ws_wait_job) {
                    FD_SET(c->fd, &rfds);
                    if (c->fd > maxfd) maxfd = c->fd;
                }
            }
        }
        for (int bi = 0; bi < RPC_MAX_BROKERS; bi++) {
            rpc_broker_t *b = &g_brokers[bi];
            if (b->fd < 0) continue;
            if (b->state == MQ_CONNECTING) {
                FD_SET(b->fd, &wfds);
                if (b->fd > maxfd) maxfd = b->fd;
            } else if (b->state == MQ_WAIT_CONNACK || b->state == MQ_WAIT_SUBACK) {
                FD_SET(b->fd, &rfds);
                if (b->fd > maxfd) maxfd = b->fd;
            } else if (b->state == MQ_READY) {
                if (g_mq_owner < 0 || g_mq_owner == bi) {
                    FD_SET(b->fd, &rfds);
                    if (b->fd > maxfd) maxfd = b->fd;
                }
            }
        }
        struct timeval tv;
        tv.tv_sec = 0;
        tv.tv_usec = 10000; /* 10ms */
        if (maxfd >= 0) {
            select(maxfd + 1, &rfds, &wfds, NULL, &tv);
        } else {
            vTaskDelay(pdMS_TO_TICKS(10));
        }

        http_poll();
        ws_poll(&rfds);
        mqtt_poll(&rfds, &wfds);
        handle_done_jobs();
    }

    /* cleanup */
    for (int i = 0; i < RPC_MAX_CONN; i++) {
        if (g_conns[i].fd >= 0) {
            close(g_conns[i].fd);
            g_conns[i].fd = -1;
        }
        g_conns[i].mode = CONN_FREE;
    }
    if (g_listen_fd >= 0) {
        close(g_listen_fd);
        g_listen_fd = -1;
    }
    for (int i = 0; i < RPC_MAX_BROKERS; i++) {
        if (g_brokers[i].fd >= 0) {
            close(g_brokers[i].fd);
            g_brokers[i].fd = -1;
        }
    }
    if (g_mtx) {
        vSemaphoreDelete(g_mtx);
        g_mtx = NULL;
    }
    g_task_running = 0;
    g_net_task = NULL;
    vTaskDelete(NULL);
}

/* ------------------------------------------------------------------------- */
/* Python module functions                                                    */
/* ------------------------------------------------------------------------- */

static void ensure_net_task(void) {
    if (g_net_task == NULL && !g_task_running) {
        g_stop = 0;
        xTaskCreate(rpc_net_task, "rpc_net", RPC_NET_STACK_WORDS, NULL, 1, &g_net_task);
    }
}

static mp_obj_t rpc_run(size_t n_args, const mp_obj_t *args) {
    if (n_args >= 1 && args[0] != mp_const_none) {
        g_port = mp_obj_get_int(args[0]);
    }
    ensure_net_task();
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_VAR_BETWEEN(rpc_run_obj, 0, 3, rpc_run);

/* 配置 HTTP/WS 服务：port, enabled, key（RPC URL 前缀 key，默认 "-"） */
static mp_obj_t rpc_http_config(size_t n_args, const mp_obj_t *args) {
    int port = RPC_HTTP_PORT_DEFAULT;
    int enabled = 1;
    if (n_args >= 1 && args[0] != mp_const_none) {
        int p = mp_obj_get_int(args[0]);
        if (p >= 1 && p <= 65535) {
            port = p;
        }
    }
    if (n_args >= 2 && args[1] != mp_const_none) {
        enabled = mp_obj_is_true(args[1]) ? 1 : 0;
    }
    if (n_args >= 3 && args[2] != mp_const_none && mp_obj_is_str(args[2])) {
        const char *k = mp_obj_str_get_str(args[2]);
        if (k && k[0]) {
            strncpy(g_rpc_key, k, sizeof(g_rpc_key) - 1);
            g_rpc_key[sizeof(g_rpc_key) - 1] = 0;
        } else {
            strcpy(g_rpc_key, "-");
        }
    }
    g_port = port;
    g_http_enabled = enabled;
    g_http_next_bind = 0;
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_VAR_BETWEEN(rpc_http_config_obj, 0, 3, rpc_http_config);

static mp_obj_t rpc_stop(void) {
    g_stop = 1;
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_0(rpc_stop_obj, rpc_stop);

void rpc_deinit(void) {
    g_stop = 1;
    uint32_t t0 = now_ms();
    while (g_task_running && now_ms() - t0 < 300) {
        vTaskDelay(pdMS_TO_TICKS(10));
    }
    if (g_task_running && g_net_task) {
        vTaskDelete(g_net_task);
        g_net_task = NULL;
        g_task_running = 0;
        if (g_mtx) {
            vSemaphoreDelete(g_mtx);
            g_mtx = NULL;
        }
    }
    for (int i = 0; i < RPC_MAX_JOBS; i++) {
        g_jobs[i].state = JOB_FREE;
    }
    g_http_conn = -1;
    g_ws_owner = -1;
    g_mq_owner = -1;
    g_listen_fd = -1;
    g_cfg_pending = 0;
    g_mqtt_enabled = 0;
    MP_STATE_VM(rpc_globals) = MP_OBJ_NULL;
}

static mp_obj_t rpc_bind_globals(mp_obj_t globals_in) {
    if (!mp_obj_is_type(globals_in, &mp_type_dict)) {
        mp_raise_TypeError(MP_ERROR_TEXT("dict required"));
    }
    MP_STATE_VM(rpc_globals) = globals_in;

    /* bind already-loaded modules into the RPC globals, like rpc.py did */
    static const struct { qstr alias; qstr name; } bindings[] = {
        { MP_QSTR_midea, MP_QSTR_feature_midea },
        { MP_QSTR_M, MP_QSTR_M },
        { MP_QSTR_json, MP_QSTR_json },
        { MP_QSTR_machine, MP_QSTR_machine },
        { MP_QSTR_network, MP_QSTR_network },
        { MP_QSTR_esp32, MP_QSTR_esp32 },
        { MP_QSTR_rpc, MP_QSTR_rpc },
    };
    nlr_buf_t nlr;
    if (nlr_push(&nlr) == 0) {
        mp_obj_t sys_mod = mp_import_name(MP_QSTR_sys, mp_const_none, MP_OBJ_NEW_SMALL_INT(0));
        mp_obj_t mods = mp_load_attr(sys_mod, MP_QSTR_modules);
        if (mp_obj_is_type(mods, &mp_type_dict)) {
            for (size_t i = 0; i < sizeof(bindings) / sizeof(bindings[0]); i++) {
                size_t nl = 0;
                const char *ns = (const char *)qstr_data(bindings[i].name, &nl);
                mp_obj_t key = mp_obj_new_str(ns, nl);
                mp_map_elem_t *e = mp_map_lookup(mp_obj_dict_get_map(mods),
                    key, MP_MAP_LOOKUP);
                if (e) {
                    mp_obj_dict_store(globals_in, MP_OBJ_NEW_QSTR(bindings[i].alias), e->value);
                }
            }
        }
        nlr_pop();
    }
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_1(rpc_bind_globals_obj, rpc_bind_globals);

static mp_obj_t rpc_reset_stat(void) {
    gc_collect();
    gc_info_t info;
    gc_info(&info);
    g_stat.low_bytes = (uint32_t)info.free;
    g_stat.req = 0;
    g_stat.err = 0;
    g_stat.reap = 0;
    return mp_obj_new_int_from_uint((mp_uint_t)info.free);
}
static MP_DEFINE_CONST_FUN_OBJ_0(rpc_reset_stat_obj, rpc_reset_stat);

static mp_obj_t rpc_stat(void) {
    gc_info_t info;
    gc_info(&info);
    stat_update_free((uint32_t)info.free);
    mp_obj_t d = mp_obj_new_dict(10);
    mp_obj_dict_store(d, MP_OBJ_NEW_QSTR(MP_QSTR_free), mp_obj_new_int_from_uint(g_stat.free_bytes));
    mp_obj_dict_store(d, MP_OBJ_NEW_QSTR(MP_QSTR_low), mp_obj_new_int_from_uint(g_stat.low_bytes));
    mp_obj_dict_store(d, MP_OBJ_NEW_QSTR(MP_QSTR_req), mp_obj_new_int_from_uint(g_stat.req));
    mp_obj_dict_store(d, MP_OBJ_NEW_QSTR(MP_QSTR_err), mp_obj_new_int_from_uint(g_stat.err));
    mp_obj_dict_store(d, MP_OBJ_NEW_QSTR(MP_QSTR_reap), mp_obj_new_int_from_uint(g_stat.reap));
    mp_obj_dict_store(d, MP_OBJ_NEW_QSTR(MP_QSTR_port), mp_obj_new_int(g_port));
    mp_obj_dict_store(d, MP_OBJ_NEW_QSTR(MP_QSTR_ver), mp_obj_new_str(RPC_STAT_VER, 3));
    mp_obj_dict_store(d, mp_obj_new_str("task", 4), mp_obj_new_int(g_task_running));
    mp_obj_dict_store(d, mp_obj_new_str("lfd", 3), mp_obj_new_int(g_listen_fd));
    mp_obj_dict_store(d, mp_obj_new_str("shw", 3), mp_obj_new_int(g_net_task ? (int)uxTaskGetStackHighWaterMark(g_net_task) : -1));
    {
        mp_obj_t mq = mp_obj_new_list(0, NULL);
        for (int bi = 0; bi < RPC_MAX_BROKERS; bi++) {
            mp_obj_t tup[4];
            tup[0] = mp_obj_new_str(g_brokers[bi].host, strlen(g_brokers[bi].host));
            tup[1] = mp_obj_new_int(g_brokers[bi].state);
            tup[2] = mp_obj_new_int(g_brokers[bi].fd);
            tup[3] = mp_obj_new_int(g_brokers[bi].backoff);
            mp_obj_list_append(mq, mp_obj_new_tuple(4, tup));
        }
        mp_obj_dict_store(d, mp_obj_new_str("mq", 2), mq);
        mp_obj_dict_store(d, mp_obj_new_str("nbr", 3), mp_obj_new_int(g_cfg.nbrokers));
        mp_obj_dict_store(d, mp_obj_new_str("pend", 4), mp_obj_new_int(g_cfg_pending));
    }

    /* idf heap info */
    nlr_buf_t nlr;
    mp_obj_t dest[3];
    if (nlr_push(&nlr) == 0) {
        mp_obj_t esp32 = mp_import_name(MP_QSTR_esp32, mp_const_none, MP_OBJ_NEW_SMALL_INT(0));
        mp_load_method(esp32, MP_QSTR_idf_heap_info, dest);
        dest[2] = MP_OBJ_NEW_SMALL_INT(4);
        mp_obj_t idf = mp_call_method_n_kw(1, 0, dest);
        mp_obj_dict_store(d, MP_OBJ_NEW_QSTR(MP_QSTR_idf), idf);
        nlr_pop();
    }
    /* ip if network module already loaded */
    if (nlr_push(&nlr) == 0) {
        mp_obj_t sys_mod = mp_import_name(MP_QSTR_sys, mp_const_none, MP_OBJ_NEW_SMALL_INT(0));
        mp_obj_t mods = mp_load_attr(sys_mod, MP_QSTR_modules);
        mp_obj_t key = mp_obj_new_str("network", 7);
        mp_map_elem_t *e = mp_map_lookup(mp_obj_dict_get_map(mods), key, MP_MAP_LOOKUP);
        if (e) {
            mp_obj_t net = e->value;
            mp_load_method(net, MP_QSTR_WLAN, dest);
            dest[2] = MP_OBJ_NEW_SMALL_INT(0);
            mp_obj_t sta = mp_call_method_n_kw(1, 0, dest);
            mp_load_method(sta, MP_QSTR_ifconfig, dest);
            mp_obj_t ifc = mp_call_method_n_kw(0, 0, dest);
            mp_obj_t ip = mp_obj_subscr(ifc, MP_OBJ_NEW_SMALL_INT(0), MP_OBJ_SENTINEL);
            mp_obj_dict_store(d, MP_OBJ_NEW_QSTR(MP_QSTR_ip), ip);
        }
        nlr_pop();
    }
    return d;
}
static MP_DEFINE_CONST_FUN_OBJ_0(rpc_stat_obj, rpc_stat);

static mp_obj_t rpc_ws_send_all(size_t n_args, const mp_obj_t *args) {
    const uint8_t *data = NULL;
    size_t dlen = 0;
    if (mp_obj_is_str(args[0])) {
        data = (const uint8_t *)mp_obj_str_get_data(args[0], &dlen);
    } else {
        mp_buffer_info_t bi;
        if (!mp_get_buffer(args[0], &bi, MP_BUFFER_READ)) {
            mp_raise_TypeError(MP_ERROR_TEXT("bytes required"));
        }
        data = (const uint8_t *)bi.buf;
        dlen = bi.len;
    }
    int op = 1;
    if (n_args >= 2) {
        op = mp_obj_get_int(args[1]);
    }
    mtx_lock();
    for (int i = 0; i < RPC_MAX_CONN; i++) {
        rpc_conn_t *c = &g_conns[i];
        if (c->mode == CONN_WS && c->fd >= 0) {
            if (ws_send_frame_fd(c->fd, (uint8_t)op, data, dlen) != 0) {
                ws_close_conn_locked(i);
            }
        }
    }
    mtx_unlock();
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_VAR_BETWEEN(rpc_ws_send_all_obj, 1, 2, rpc_ws_send_all);

static void build_default_client_id(char *out, size_t cap) {
    uint8_t mac[6] = {0};
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    snprintf(out, cap, "c3rpc-%02x%02x%02x", mac[3], mac[4], mac[5]);
}

static mp_obj_t rpc_mqtt_start(size_t n_args, const mp_obj_t *args) {
    /* args: topic, brokers(list), reply_topic=None, client_id=None */
    if (n_args < 2) {
        mp_raise_TypeError(MP_ERROR_TEXT("topic and brokers required"));
    }
    rpc_cfg_t cfg;
    memset(&cfg, 0, sizeof(cfg));
    size_t tl = 0;
    copy_obj_str(args[0], cfg.topic, sizeof(cfg.topic), &tl);
    if (tl == 0) {
        mp_raise_ValueError(MP_ERROR_TEXT("empty topic"));
    }
    if (n_args >= 3 && args[2] != mp_const_none) {
        copy_obj_str(args[2], cfg.reply_topic, sizeof(cfg.reply_topic), NULL);
    }
    if (n_args >= 4 && args[3] != mp_const_none) {
        copy_obj_str(args[3], cfg.client_id, sizeof(cfg.client_id), NULL);
    } else {
        build_default_client_id(cfg.client_id, sizeof(cfg.client_id));
    }
    mp_obj_t brokers = args[1];
    size_t n = 0;
    mp_obj_t *items = NULL;
    if (mp_obj_is_type(brokers, &mp_type_list)) {
        mp_obj_list_get(brokers, &n, &items);
    } else if (mp_obj_is_type(brokers, &mp_type_tuple)) {
        mp_obj_tuple_get(brokers, &n, &items);
    } else {
        mp_raise_TypeError(MP_ERROR_TEXT("brokers must be list"));
    }
    for (size_t i = 0; i < n && cfg.nbrokers < RPC_MAX_BROKERS; i++) {
        mp_obj_t item = items[i];
        char host[64];
        host[0] = 0;
        uint16_t port = 1883;
        if (mp_obj_is_str(item)) {
            size_t l = 0;
            const char *s = mp_obj_str_get_data(item, &l);
            /* support host:port */
            const char *colon = NULL;
            for (size_t k = 0; k < l; k++) {
                if (s[k] == ':') colon = s + k;
            }
            if (colon) {
                size_t hl = (size_t)(colon - s);
                if (hl >= sizeof(host)) hl = sizeof(host) - 1;
                memcpy(host, s, hl);
                host[hl] = 0;
                port = (uint16_t)strtoul(colon + 1, NULL, 10);
            } else {
                size_t hl = l < sizeof(host) - 1 ? l : sizeof(host) - 1;
                memcpy(host, s, hl);
                host[hl] = 0;
            }
        } else if (mp_obj_is_type(item, &mp_type_list) || mp_obj_is_type(item, &mp_type_tuple)) {
            size_t m = 0;
            mp_obj_t *it = NULL;
            if (mp_obj_is_type(item, &mp_type_list)) {
                mp_obj_list_get(item, &m, &it);
            } else {
                mp_obj_tuple_get(item, &m, &it);
            }
            if (m >= 1) {
                copy_obj_str(it[0], host, sizeof(host), NULL);
            }
            if (m >= 2) {
                port = (uint16_t)mp_obj_get_int(it[1]);
            }
        } else {
            continue;
        }
        if (host[0]) {
            strncpy(cfg.host[cfg.nbrokers], host, sizeof(cfg.host[0]) - 1);
            cfg.port[cfg.nbrokers] = port ? port : 1883;
            cfg.nbrokers++;
        }
    }
    if (cfg.nbrokers == 0) {
        mp_raise_ValueError(MP_ERROR_TEXT("no brokers"));
    }
    mtx_lock();
    g_cfg_stage = cfg;
    g_cfg_pending = 1;
    mtx_unlock();
    ensure_net_task();
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_VAR_BETWEEN(rpc_mqtt_start_obj, 2, 4, rpc_mqtt_start);

static mp_obj_t rpc_mqtt_stop(void) {
    mtx_lock();
    memset(&g_cfg_stage, 0, sizeof(g_cfg_stage));
    g_cfg_pending = 1;
    mtx_unlock();
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_0(rpc_mqtt_stop_obj, rpc_mqtt_stop);

static const mp_rom_map_elem_t rpc_module_globals_table[] = {
    { MP_ROM_QSTR(MP_QSTR___name__), MP_ROM_QSTR(MP_QSTR__rpc) },
    { MP_ROM_QSTR(MP_QSTR_run), MP_ROM_PTR(&rpc_run_obj) },
    { MP_ROM_QSTR(MP_QSTR_http_config), MP_ROM_PTR(&rpc_http_config_obj) },
    { MP_ROM_QSTR(MP_QSTR_stop), MP_ROM_PTR(&rpc_stop_obj) },
    { MP_ROM_QSTR(MP_QSTR_stat), MP_ROM_PTR(&rpc_stat_obj) },
    { MP_ROM_QSTR(MP_QSTR_reset_stat), MP_ROM_PTR(&rpc_reset_stat_obj) },
    { MP_ROM_QSTR(MP_QSTR_ws_send_all), MP_ROM_PTR(&rpc_ws_send_all_obj) },
    { MP_ROM_QSTR(MP_QSTR_mqtt_start), MP_ROM_PTR(&rpc_mqtt_start_obj) },
    { MP_ROM_QSTR(MP_QSTR_mqtt_stop), MP_ROM_PTR(&rpc_mqtt_stop_obj) },
    { MP_ROM_QSTR(MP_QSTR__bind_globals), MP_ROM_PTR(&rpc_bind_globals_obj) },
};
static MP_DEFINE_CONST_DICT(rpc_module_globals, rpc_module_globals_table);

const mp_obj_module_t mp_module_rpc = {
    .base = { &mp_type_module },
    .globals = (mp_obj_dict_t *)&rpc_module_globals,
};

MP_REGISTER_MODULE(MP_QSTR__rpc, mp_module_rpc);
