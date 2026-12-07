#include "ctrl_srv.h"
#include "app_config.h"
#include "app_state.h"
#include "heater.h"
#include "net_conn.h"

#include <stdio.h>
#include <string.h>
#include <errno.h>
#include <stdlib.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "esp_timer.h"
#include "esp_system.h"
#include "lwip/sockets.h"
#include "lwip/inet.h"
#include "sdkconfig.h"


static const char *TAG = "ctrl";

#define RECV_TIMEOUT_MS   500
#define HOST_OFFLINE_MS   3500
#define SEND_TIMEOUT_MS   800
/*
 * 客户端存活判据：连续这么久收不到任何报文就主动断开。
 * 不能只靠 HOST_OFFLINE_MS（3.5s 只用于"停止推遥测"）——那条路径不改连接状态，
 * 一条半开连接（拔网线、WiFi 掉线、上位机被杀且 FIN 丢失）会永久占住唯一席位，
 * 后来的上位机只能排进 listen backlog：TCP 显示"已连接"，但一个字节都收不到（E-020）。
 */
#define CLIENT_IDLE_MS    15000

/* 主动连接模式（v0.2.0 起设备是客户端） */
#define CONNECT_TIMEOUT_MS  3000
#define RECONNECT_MIN_MS    1000
#define RECONNECT_MAX_MS    15000
#define PING_PERIOD_MS      1000

#define DEDUP_SLOTS       8

static SemaphoreHandle_t s_tx_lock;
static SemaphoreHandle_t s_fd_lock;
static SemaphoreHandle_t s_target_lock;   /* 保护 s_host/s_port 热更新 */
static int      s_cfd = -1;          /* 到上位机的控制连接 fd，-1 = 未连接 */
static uint16_t s_port = 8888;
static char     s_host[16];          /* 上位机 IP（app_config.host_ip），连接目标 */
static volatile bool s_run;

static uint32_t s_push_seq;
static uint32_t s_log_cursor;
static volatile int64_t s_last_rx_us;   /* 最后一次收到任何报文的时间 */
static volatile int64_t s_last_pong_us; /* 最后一次收到 PONG（保活判据） */
static volatile int64_t s_last_ping_tx_us;

/* 指令幂等去重：(seq, cmd) 3 秒窗口 */
typedef struct {
    uint32_t seq;
    uint8_t  cmd;
    int64_t  ts_us;
} dedup_t;
static dedup_t s_dedup[DEDUP_SLOTS];
static int     s_dedup_idx;

typedef struct {
    uint8_t  code;
    char     detail[64];
} evt_t;
static evt_t s_evt_q[8];
static int   s_evt_head, s_evt_tail;

/* ---------------- 发送 ---------------- */
static int raw_send(int fd, const uint8_t *buf, size_t len)
{
    size_t off = 0;
    while (off < len) {
        int n = send(fd, buf + off, len - off, 0);
        if (n <= 0) return -1;
        off += (size_t)n;
    }
    return 0;
}

void ctrl_srv_send(uint8_t type, uint32_t seq, const tlv_w_t *payload)
{
    uint8_t pkt[PROTO_HDR_LEN + PROTO_MAX_PAYLOAD];
    size_t n = proto_build(pkt, sizeof(pkt), type, seq, payload);
    if (n == 0) return;

    xSemaphoreTake(s_fd_lock, portMAX_DELAY);
    int fd = s_cfd;
    xSemaphoreGive(s_fd_lock);
    if (fd < 0) return;

    xSemaphoreTake(s_tx_lock, portMAX_DELAY);
    int rc = raw_send(fd, pkt, n);
    xSemaphoreGive(s_tx_lock);

    if (rc != 0) {
        APP_LOGW(TAG, "发送失败，标记客户端断开");
        xSemaphoreTake(s_fd_lock, portMAX_DELAY);
        if (s_cfd == fd) {
            close(fd);
            s_cfd = -1;
        }
        xSemaphoreGive(s_fd_lock);
    }
}

static void send_ack(uint32_t seq, uint8_t cmd, uint8_t result, const char *msg)
{
    uint8_t buf[PROTO_MAX_PAYLOAD];
    tlv_w_t w;
    tlv_w_init(&w, buf, sizeof(buf));
    tlv_put_u8(&w, TAG_CMD, cmd);
    tlv_put_u8(&w, TAG_RESULT, result);
    if (msg && msg[0]) tlv_put_str(&w, TAG_MSG, msg);
    ctrl_srv_send(MSG_COMMAND_ACK, seq, &w);
}

static void send_config_snapshot(uint32_t seq)
{
    app_config_t c;
    app_config_snapshot(&c);
    app_state_t st;
    app_state_get(&st);

    uint8_t buf[PROTO_MAX_PAYLOAD];
    tlv_w_t w;
    tlv_w_init(&w, buf, sizeof(buf));
    tlv_put_str(&w, TAG_CFG_WIFI_SSID, c.wifi_ssid);
    tlv_put_str(&w, TAG_CFG_WIFI_PASS, c.wifi_pass);
    tlv_put_str(&w, TAG_CFG_HOST_IP, c.host_ip);
    tlv_put_u16(&w, TAG_CFG_CTRL_PORT, c.ctrl_port);
    tlv_put_u32(&w, TAG_CFG_UART_BAUD, c.uart_baud);
    tlv_put_str(&w, TAG_WIFI_SSID, st.ssid);
    tlv_put_str(&w, TAG_IP_ADDR, st.ip);
    ctrl_srv_send(MSG_CONFIG_SNAPSHOT, seq, &w);
}

static void send_telemetry(void)
{
    app_state_t st;
    app_state_get(&st);

    uint8_t buf[PROTO_MAX_PAYLOAD];
    tlv_w_t w;
    tlv_w_init(&w, buf, sizeof(buf));
    /* 温度只发一个字段：设备已做完 1 字节回绕补偿（和兼容帧的换算），
     * 上位机直接采信，不再带 TEMP_RAW / TEMP_SRC（E-065）。 */
    tlv_put_i16(&w, TAG_TEMP_C, st.temp_c);
    tlv_put_u8 (&w, TAG_TEMP_VALID, st.temp_valid ? 1 : 0);
    tlv_put_u8 (&w, TAG_FLAME, st.flame);
    tlv_put_u8 (&w, TAG_LEVEL, st.level);
    tlv_put_u32(&w, TAG_UART_ERR, heater_err_count());
    tlv_put_i16(&w, TAG_RSSI, st.rssi);
    tlv_put_u32(&w, TAG_UPTIME_MS, st.uptime_ms);
    tlv_put_u32(&w, TAG_BOOT_MS, st.boot_ms);
    tlv_put_u64(&w, TAG_UNIX_MS, app_state_unix_ms());
    tlv_put_str(&w, TAG_WIFI_SSID, st.ssid);
    tlv_put_str(&w, TAG_IP_ADDR, st.ip);
    ctrl_srv_send(MSG_TELEMETRY, ++s_push_seq, &w);
}

/* ---------------- 指令 ---------------- */
static bool dedup_hit(uint32_t seq, uint8_t cmd)
{
    int64_t now = esp_timer_get_time();
    for (int i = 0; i < DEDUP_SLOTS; i++) {
        if (s_dedup[i].seq == seq && s_dedup[i].cmd == cmd &&
            now - s_dedup[i].ts_us < 3000000LL) {
            return true;
        }
    }
    s_dedup[s_dedup_idx].seq = seq;
    s_dedup[s_dedup_idx].cmd = cmd;
    s_dedup[s_dedup_idx].ts_us = now;
    s_dedup_idx = (s_dedup_idx + 1) % DEDUP_SLOTS;
    return false;
}

static void handle_command(uint8_t cmd, uint32_t seq, const uint8_t *p, uint16_t len)
{
    if (dedup_hit(seq, cmd)) {
        APP_LOGW(TAG, "重复指令 seq=%u cmd=0x%02X，忽略", (unsigned)seq, cmd);
        send_ack(seq, cmd, RES_OK, "duplicated");
        return;
    }

    switch (cmd) {
    case CMD_SET_LEVEL: {
        uint8_t level;
        if (!tlv_find_u8(p, len, TAG_LEVEL, &level)) {
            send_ack(seq, cmd, RES_INVALID_PARAM, "缺少档位");
            return;
        }
        /* 只校验协议取值范围，不做任何策略判断 */
        if (!heater_level_valid(level)) {
            send_ack(seq, cmd, RES_INVALID_PARAM, "档位非法（仅 0x01/0x09/0x0E）");
            return;
        }
        /* 纯转发：原样把档位写进 0xCC 帧，设备侧不记录、不推断、不干预。
         * ACK 在写帧完成后立即返回（只证明字节进了 UART）；模块是否采纳由
         * heater 层的回显确认闭环补发兜底，结果以设备日志为准（E-066）。
         * 上位机 ACK 超时重试复用同一 seq，会被下面的 dedup_hit 判重——
         * 这是刻意的：调火帧幂等，重复写没有意义，真正的补发交给离模块
         * 最近的一层做，避免网络抖动叠加上串口抖动。 */
        esp_err_t err = heater_set_level(level);
        if (err == ESP_OK) {
            send_ack(seq, cmd, RES_OK, heater_level_name(level));
        } else {
            send_ack(seq, cmd, RES_UART_TIMEOUT, "串口无应答");
        }
        break;
    }
    case CMD_FLAME_OFF: {
        /* 灶位（TAG_MODULE：1=左 2=右 3=双，缺省按双灶关）与档位（TAG_LEVEL，原样写进 byte2）
         * 都由上位机带下来。设备只搬字节 —— 不自己挑档位、不判断该关哪一边（E-038）。 */
        uint8_t side  = HEATER_SIDE_BOTH;
        uint8_t level = 0x00;
        tlv_find_u8(p, len, TAG_MODULE, &side);
        tlv_find_u8(p, len, TAG_LEVEL, &level);

        esp_err_t err = heater_flame_off(side, level);
        const char *what = (side == HEATER_SIDE_LEFT)  ? "左灶已关火"
                         : (side == HEATER_SIDE_RIGHT) ? "右灶已关火"
                                                       : "左右灶已关火";
        send_ack(seq, cmd, err == ESP_OK ? RES_OK : RES_UART_TIMEOUT,
                 err == ESP_OK ? what : "串口无应答");
        break;
    }
    case CMD_SNIFF_START:
        heater_set_sniff(true);
        send_ack(seq, cmd, RES_OK, "抓包已开启");
        break;
    case CMD_SNIFF_STOP:
        heater_set_sniff(false);
        send_ack(seq, cmd, RES_OK, "抓包已关闭");
        break;
    case CMD_SAVE_CONFIG: {
        esp_err_t err = app_config_save();
        send_ack(seq, cmd, err == ESP_OK ? RES_OK : RES_NVS, err == ESP_OK ? "已保存" : "保存失败");
        break;
    }
    case CMD_REBOOT:
        send_ack(seq, cmd, RES_OK, "设备重启中");
        vTaskDelay(pdMS_TO_TICKS(300));
        esp_restart();
        break;
    default:
        send_ack(seq, cmd, RES_UNSUPPORTED, "未知指令");
        break;
    }
}

/* ---------------- 接收 ---------------- */
static int recv_exact(int fd, uint8_t *buf, size_t len)
{
    size_t off = 0;
    while (off < len) {
        int n = recv(fd, buf + off, len - off, 0);
        if (n > 0) {
            off += (size_t)n;
            continue;
        }
        if (n == 0) return -1;                       /* 对端关闭 */
        if (errno == EAGAIN || errno == EWOULDBLOCK) return 1;  /* 超时，上层继续 */
        return -1;
    }
    return 0;
}

static void dispatch(uint8_t type, uint32_t seq, const uint8_t *p, uint16_t len)
{
    s_last_rx_us = esp_timer_get_time();
    app_state_set_host_online(true);

    switch (type) {
    case MSG_HELLO_ACK: {
        /* 主动连接模式下，设备发 HELLO、上位机回 ACK */
        uint8_t peer_ver = 0;
        tlv_find_u8(p, len, TAG_PROTO_VER, &peer_ver);
        APP_LOGI(TAG, "上位机握手完成 proto=%u", (unsigned)peer_ver);
        break;
    }
    case MSG_HELLO: {
        uint8_t buf[PROTO_MAX_PAYLOAD];
        tlv_w_t w;
        tlv_w_init(&w, buf, sizeof(buf));
        uint8_t dev[32];
        snprintf((char *)dev, sizeof(dev), "%s", CONFIG_APP_DEVICE_NAME);
        app_state_t st;
        app_state_get(&st);
        tlv_put_u8 (&w, TAG_PROTO_VER, PROTO_VERSION);
        tlv_put_u8 (&w, TAG_FW_MAJOR, APP_FW_MAJOR);
        tlv_put_u8 (&w, TAG_FW_MINOR, APP_FW_MINOR);
        tlv_put_u8 (&w, TAG_FW_PATCH, APP_FW_PATCH);
        tlv_put_u16(&w, TAG_CAPS, APP_CAPS);
        tlv_put_str(&w, TAG_DEV_ID, (const char *)dev);
        tlv_put_u32(&w, TAG_BOOT_MS, st.boot_ms);
        ctrl_srv_send(MSG_HELLO_ACK, seq, &w);
        APP_LOGI(TAG, "上位机握手完成");
        break;
    }
    case MSG_PING: {
        s_last_pong_us = s_last_rx_us;
        uint8_t buf[64];
        tlv_w_t w;
        tlv_w_init(&w, buf, sizeof(buf));
        tlv_put_u32(&w, TAG_BOOT_MS, app_state_boot_ms());
        tlv_put_u64(&w, TAG_UNIX_MS, app_state_unix_ms());
        ctrl_srv_send(MSG_PONG, seq, &w);
        break;
    }
    case MSG_PONG: {
        /* 保活应答：设备 1Hz 发 PING，上位机回 PONG。这里只记时间，不回包。
         * 早期没有这个分支，PONG 落到 default，于是设备每秒打一条
         * "未知消息类型 0x41"并转发到上位机日志面板——不是故障，但会把
         * 真正有用的日志冲掉，也让人误以为协议对不上（E-045）。 */
        s_last_pong_us = s_last_rx_us;
        break;
    }
    case MSG_COMMAND: {
        uint8_t cmd;
        if (!tlv_find_u8(p, len, TAG_CMD, &cmd)) {
            send_ack(seq, 0, RES_INVALID_PARAM, "缺少指令码");
            return;
        }
        handle_command(cmd, seq, p, len);
        break;
    }
    case MSG_GET_CONFIG:
        send_config_snapshot(seq);
        break;
    case MSG_SET_CONFIG: {
        esp_err_t err = app_config_apply_tlv(p, len);
        if (err == ESP_OK) {
            err = app_config_save();
        }
        if (err == ESP_OK) {
            app_config_t c;
            app_config_snapshot(&c);
            app_event_raise(APP_EVENT_F_CFG);
            send_ack(seq, 0, RES_OK, "配置已保存");
            send_config_snapshot(seq);
            APP_LOGI(TAG, "配置已更新 控制口=%u 波特率=%u",
                     c.ctrl_port, (unsigned)c.uart_baud);
        } else if (err == ESP_ERR_INVALID_ARG || err == ESP_ERR_NOT_SUPPORTED) {
            /* 未知/越界 tag：别让上位机误以为是 NVS 故障 */
            send_ack(seq, 0, RES_INVALID_PARAM, "参数非法或设备不支持");
        } else {
            send_ack(seq, 0, RES_NVS, "保存失败");
        }
        break;
    }
    case MSG_TIME_SYNC: {
        uint64_t host_ms;
        if (tlv_find_u64(p, len, TAG_HOST_UNIX, &host_ms)) {
            app_state_time_sync(host_ms);
            uint8_t buf[64];
            tlv_w_t w;
            tlv_w_init(&w, buf, sizeof(buf));
            tlv_put_u32(&w, TAG_BOOT_MS, app_state_boot_ms());
            tlv_put_u64(&w, TAG_UNIX_MS, app_state_unix_ms());
            ctrl_srv_send(MSG_TIME_SYNC_ACK, seq, &w);
        }
        break;
    }
    default:
        APP_LOGW(TAG, "未知消息类型 0x%02X", type);
        break;
    }
}

static void serve_client(int fd)
{
    int one = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
#if defined(TCP_KEEPIDLE)
    /* 内核探活做兜底（是否生效取决于 CONFIG_LWIP_TCP_KEEPALIVE），
     * 主判据仍是下面的应用层空闲超时，不依赖该选项 */
    int ka_idle = 5, ka_intvl = 2, ka_cnt = 3;
    setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &one, sizeof(one));
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPIDLE, &ka_idle, sizeof(ka_idle));
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPINTVL, &ka_intvl, sizeof(ka_intvl));
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPCNT, &ka_cnt, sizeof(ka_cnt));
#endif
    struct timeval tv = { .tv_sec = 0, .tv_usec = RECV_TIMEOUT_MS * 1000 };
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    tv.tv_sec = SEND_TIMEOUT_MS / 1000;
    tv.tv_usec = (SEND_TIMEOUT_MS % 1000) * 1000;
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    static uint8_t payload[PROTO_MAX_PAYLOAD];
    uint8_t hdr[PROTO_HDR_LEN];

    while (s_run) {
        xSemaphoreTake(s_fd_lock, portMAX_DELAY);
        bool alive = (s_cfd == fd);
        xSemaphoreGive(s_fd_lock);
        if (!alive) break;

        int rc = recv_exact(fd, hdr, PROTO_HDR_LEN);
        if (rc == 1) {
            /* 读超时：先确认这条连接是不是已经死了，再决定继续等 */
            int64_t idle_ms = (esp_timer_get_time() - s_last_rx_us) / 1000;
            if (idle_ms > CLIENT_IDLE_MS) {
                APP_LOGW(TAG, "控制通道空闲 %lld ms 无任何报文，判定连接失效，主动断开",
                         (long long)idle_ms);
                break;
            }
            continue;
        }
        if (rc < 0) break;

        uint8_t type;
        uint32_t seq;
        uint16_t plen;
        if (proto_decode_header(hdr, &type, &seq, &plen) != ESP_OK) {
            APP_LOGW(TAG, "包头非法，断开");
            break;
        }
        if (plen > 0) {
            if (recv_exact(fd, payload, plen) != 0) break;
        }
        dispatch(type, seq, payload, plen);
    }

    xSemaphoreTake(s_fd_lock, portMAX_DELAY);
    if (s_cfd == fd) {
        close(fd);
        s_cfd = -1;
    }
    xSemaphoreGive(s_fd_lock);
    app_state_set_host_online(false);
    APP_LOGW(TAG, "控制通道断开");
}

/* ---------------- 主动连接上位机 ---------------- */
static void send_hello(void)
{
    app_state_t st;
    app_state_get(&st);

    uint8_t buf[PROTO_MAX_PAYLOAD];
    tlv_w_t w;
    tlv_w_init(&w, buf, sizeof(buf));
    tlv_put_u8 (&w, TAG_PROTO_VER, PROTO_VERSION);
    tlv_put_u8 (&w, TAG_FW_MAJOR, APP_FW_MAJOR);
    tlv_put_u8 (&w, TAG_FW_MINOR, APP_FW_MINOR);
    tlv_put_u8 (&w, TAG_FW_PATCH, APP_FW_PATCH);
    tlv_put_u16(&w, TAG_CAPS, APP_CAPS);
    tlv_put_str(&w, TAG_DEV_ID, CONFIG_APP_DEVICE_NAME);
    tlv_put_u32(&w, TAG_BOOT_MS, st.boot_ms);
    ctrl_srv_send(MSG_HELLO, ++s_push_seq, &w);
}

/*
 * 带超时的 connect 由 net_conn 组件提供：上位机没开机时 ARP 解析会拖十几秒，
 * 阻塞式 connect 会让重连退避完全失效（表现为卡住不动）。
 */
static void ctrl_task(void *arg)
{
    uint32_t backoff = RECONNECT_MIN_MS;

    while (s_run) {
        /* 取目标快照：配网可能在任意时刻改 host/port，不能在 connect 与日志之间
         * 直接读全局值（会打印 A、实际连了 B，现场排查直接被带偏）。 */
        char host[16];
        uint16_t port;
        xSemaphoreTake(s_target_lock, portMAX_DELAY);
        snprintf(host, sizeof(host), "%s", s_host);
        port = s_port;
        xSemaphoreGive(s_target_lock);

        int fd = net_conn_connect(host, port, CONNECT_TIMEOUT_MS);
        if (fd < 0) {
            APP_LOGW(TAG, "连接上位机 %s:%u 失败，%u ms 后重试",
                     host, (unsigned)port, (unsigned)backoff);
            vTaskDelay(pdMS_TO_TICKS(backoff));
            backoff = (backoff * 2 > RECONNECT_MAX_MS) ? RECONNECT_MAX_MS : backoff * 2;
            continue;
        }

        backoff = RECONNECT_MIN_MS;
        xSemaphoreTake(s_fd_lock, portMAX_DELAY);
        s_cfd = fd;
        s_last_rx_us   = esp_timer_get_time();
        s_last_pong_us = s_last_rx_us;
        xSemaphoreGive(s_fd_lock);

        APP_LOGI(TAG, "已连接上位机 %s:%u", host, (unsigned)port);
        send_hello();
        serve_client(fd);

        APP_LOGW(TAG, "控制通道断开，%u ms 后重连", (unsigned)RECONNECT_MIN_MS);
        vTaskDelay(pdMS_TO_TICKS(RECONNECT_MIN_MS));
    }
    vTaskDelete(NULL);
}

/* ---------------- 推送任务 ---------------- */
static void push_task(void *arg)
{
    const TickType_t period = pdMS_TO_TICKS(1000 / CONFIG_APP_TELEMETRY_HZ);
    app_log_item_t logs[8];

    while (s_run) {
        vTaskDelay(period);

        if (s_cfd < 0) {
            /* 无连接：不推送遥测，也不做任何补偿动作 */
            app_state_set_host_online(false);
            continue;
        }

        /* 主动保活：设备是客户端，由它以 1Hz 发 PING，上位机回 PONG */
        int64_t now = esp_timer_get_time();
        if (now - s_last_ping_tx_us >= PING_PERIOD_MS * 1000LL) {
            s_last_ping_tx_us = now;
            uint8_t pbuf[64];
            tlv_w_t pw;
            tlv_w_init(&pw, pbuf, sizeof(pbuf));
            tlv_put_u32(&pw, TAG_BOOT_MS, app_state_boot_ms());
            tlv_put_u64(&pw, TAG_UNIX_MS, app_state_unix_ms());
            ctrl_srv_send(MSG_PING, ++s_push_seq, &pw);
        }

        int64_t idle_us = now - s_last_rx_us;
        if (idle_us > HOST_OFFLINE_MS * 1000LL) {
            /* 上位机离线：只停止遥测，绝不代上位机做任何动作。
             * 温度判断、降档、关火全部由上位机决策，设备只执行转发。 */
            app_state_set_host_online(false);
        } else {
            app_state_set_host_online(true);
            send_telemetry();
        }

        /* 日志转发 */
        int n = app_log_drain(s_log_cursor, logs, 8, &s_log_cursor);
        for (int i = 0; i < n; i++) {
            uint8_t buf[PROTO_MAX_PAYLOAD];
            tlv_w_t w;
            tlv_w_init(&w, buf, sizeof(buf));
            tlv_put_u8 (&w, TAG_LEVEL_LOG, logs[i].level);
            tlv_put_str(&w, TAG_MODULE, logs[i].module);
            tlv_put_str(&w, TAG_MSG, logs[i].msg);
            tlv_put_u32(&w, TAG_UPTIME_MS, logs[i].uptime_ms);
            ctrl_srv_send(MSG_LOG, logs[i].seq, &w);
        }

        /* 事件转发 */
        while (s_evt_head != s_evt_tail) {
            evt_t e = s_evt_q[s_evt_head];
            s_evt_head = (s_evt_head + 1) % 8;
            uint8_t buf[PROTO_MAX_PAYLOAD];
            tlv_w_t w;
            tlv_w_init(&w, buf, sizeof(buf));
            tlv_put_u8 (&w, TAG_EVENT, e.code);
            tlv_put_str(&w, TAG_MSG, e.detail);
            ctrl_srv_send(MSG_EVENT, 0, &w);
        }

        /* 状态标志位变化也转成事件 */
        uint32_t flags = app_event_take();
        if (flags & APP_EVENT_F_LEVEL) ctrl_srv_post_event(EVT_STOVE_LEVEL, "档位变更");
        if (flags & APP_EVENT_F_FLAME) ctrl_srv_post_event(EVT_STOVE_FLAME, "开火状态变更");
        if (flags & APP_EVENT_F_CFG)   ctrl_srv_post_event(EVT_CFG_SAVED, "配置更新");
        if (flags & APP_EVENT_F_BLE)   ctrl_srv_post_event(EVT_BLE_ON, "蓝牙状态变更");
        if (flags & APP_EVENT_F_WIFI)  ctrl_srv_post_event(EVT_WIFI_UP, "WiFi 状态变更");
    }
    vTaskDelete(NULL);
}

/* ---------------- 对外 ---------------- */
void ctrl_srv_post_event(uint8_t event_code, const char *detail)
{
    int next = (s_evt_tail + 1) % 8;
    if (next == s_evt_head) return;      /* 队列满，丢弃 */
    s_evt_q[s_evt_tail].code = event_code;
    snprintf(s_evt_q[s_evt_tail].detail, sizeof(s_evt_q[s_evt_tail].detail), "%s",
             detail ? detail : "");
    s_evt_tail = next;
}

esp_err_t ctrl_srv_start(const char *host_ip, uint16_t port)
{
    if (!host_ip || !host_ip[0]) {
        APP_LOGE(TAG, "未配置上位机 IP，控制通道无法启动（请在 menuconfig/配网里设置 host）");
        return ESP_ERR_INVALID_ARG;
    }
    snprintf(s_host, sizeof(s_host), "%s", host_ip);
    s_port = port;
    s_run = true;
    s_tx_lock = xSemaphoreCreateMutex();
    s_fd_lock = xSemaphoreCreateMutex();
    if (!s_target_lock) s_target_lock = xSemaphoreCreateMutex();
    if (!s_tx_lock || !s_fd_lock || !s_target_lock) return ESP_ERR_NO_MEM;

    if (xTaskCreatePinnedToCore(ctrl_task, "ctrl", 6144, NULL, 8, NULL, 0) != pdPASS) {
        return ESP_ERR_NO_MEM;
    }
    if (xTaskCreatePinnedToCore(push_task, "ctrl_push", 5120, NULL, 4, NULL, 1) != pdPASS) {
        return ESP_ERR_NO_MEM;
    }
    APP_LOGI(TAG, "启动完成 -> 上位机 %s:%u，遥测 %dHz", s_host, (unsigned)s_port,
             CONFIG_APP_TELEMETRY_HZ);
    return ESP_OK;
}

bool ctrl_srv_connected(void)
{
    bool v;
    if (!s_fd_lock) return false;          /* 控制通道尚未启动 */
    xSemaphoreTake(s_fd_lock, portMAX_DELAY);
    v = (s_cfd >= 0);
    xSemaphoreGive(s_fd_lock);
    return v;
}

void ctrl_srv_set_target(const char *host_ip, uint16_t port)
{
    if (!host_ip || !host_ip[0] || port == 0) return;

    bool changed;
    if (s_target_lock) {
        xSemaphoreTake(s_target_lock, portMAX_DELAY);
        changed = (strcmp(s_host, host_ip) != 0 || s_port != port);
        if (changed) {
            snprintf(s_host, sizeof(s_host), "%s", host_ip);
            s_port = port;
        }
        xSemaphoreGive(s_target_lock);
    } else {
        /* 控制通道还没启动（例如无 WiFi 时先配网）：此时无并发，直接写。
         * app_main 启动 ctrl_srv 前会重新取一次配置快照，仍以最新值为准。 */
        changed = (strcmp(s_host, host_ip) != 0 || s_port != port);
        if (changed) {
            snprintf(s_host, sizeof(s_host), "%s", host_ip);
            s_port = port;
        }
    }
    if (!changed) return;

    APP_LOGI(TAG, "配网更新连接目标 -> %s:%u（无需重启）", s_host, (unsigned)s_port);

    /* 只 shutdown、不改 s_cfd：close 仍由 serve_client 尾部负责，
     * 在这里把 s_cfd 置 -1 会让 serve_client 跳过 close，泄漏 fd。 */
    if (s_fd_lock) {
        xSemaphoreTake(s_fd_lock, portMAX_DELAY);
        int fd = s_cfd;
        xSemaphoreGive(s_fd_lock);
        if (fd >= 0) shutdown(fd, SHUT_RDWR);
    }
}
