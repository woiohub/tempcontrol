#include "video_srv.h"
#include "camera_hal.h"
#include "app_config.h"
#include "app_state.h"
#include "proto.h"
#include "net_conn.h"

#include <stdio.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "img_converters.h"
#include "lwip/sockets.h"
#include "lwip/inet.h"

static const char *TAG = "video";

#define JPEG_CAP_MAX   (96 * 1024)      /* VGA 高质量时的上界 */
#define TX_TIMEOUT_MS  800

typedef struct {
    uint8_t *buf;
    size_t   len;
    uint32_t seq;
    uint32_t boot_ms;
    uint32_t unix_ms;
} frame_slot_t;

static SemaphoreHandle_t s_slot_lock;
static SemaphoreHandle_t s_frame_sig;      /* 二值信号量：有新帧 */
static SemaphoreHandle_t s_target_lock;    /* 保护 s_host/s_port 热更新 */
static volatile int      s_vfd = -1;       /* 当前视频连接 fd，供热更新 shutdown 唤醒 */
static frame_slot_t      s_ready;          /* 待发送的最新帧 */
static bool              s_ready_valid;

static uint8_t *s_enc_buf;                 /* 编码区（PSRAM，frame2jpg_cb 直接写入） */
static uint8_t *s_tx_buf;                  /* 发送拷出区（PSRAM） */

static volatile uint16_t s_fps = 15;
static volatile bool     s_run;
static volatile bool     s_client;
static uint16_t          s_port = 8889;
static char              s_host[16];       /* 上位机 IP（与 app_config.host_ip 一致） */

static uint32_t s_seq;
static uint32_t s_drop;
static uint32_t s_sent;
static uint32_t s_err;
static uint32_t s_captured;
static uint32_t s_encoded;
static float    s_fps_actual;

/* ---------------- JPEG 编码：写入预分配 PSRAM 缓冲，零动态分配 ---------------- */
typedef struct {
    uint8_t *dst;
    size_t   cap;
    size_t   len;
    bool     ovf;
} jpg_sink_t;

static size_t jpg_sink_cb(void *arg, size_t index, const void *data, size_t len)
{
    jpg_sink_t *s = (jpg_sink_t *)arg;
    if (s->len + len > s->cap) {
        s->ovf = true;
        return 0;
    }
    memcpy(s->dst + s->len, data, len);
    s->len += len;
    return len;
}

static size_t encode_frame(camera_fb_t *fb)
{
    camera_info_t info;
    camera_hal_info(&info);

    if (fb->format == PIXFORMAT_JPEG) {
        size_t n = fb->len;
        if (n > JPEG_CAP_MAX) n = JPEG_CAP_MAX;
        memcpy(s_enc_buf, fb->buf, n);
        return n;
    }

    /* 直接编码进编码区：与 ready 槽位分离，保证消费端永远看不到半帧 */
    jpg_sink_t sink = { .dst = s_enc_buf, .cap = JPEG_CAP_MAX, .len = 0, .ovf = false };
    uint8_t q = camera_hal_quality();
    if (!frame2jpg_cb(fb, q, jpg_sink_cb, &sink) || sink.ovf || sink.len == 0) {
        return 0;
    }
    return sink.len;
}

/* ---------------- 采集任务 ---------------- */
static void capture_task(void *arg)
{
    TickType_t last = xTaskGetTickCount();
    uint32_t win_count = 0;
    int64_t  win_start = esp_timer_get_time();

    int64_t last_frame_us  = esp_timer_get_time();   /* 最近一次成功取帧 */
    int     fail_streak    = 0;
    int64_t last_recover   = 0;
    bool    first_encoded  = false;

    while (s_run) {
        camera_fb_t *fb = esp_camera_fb_get();
        if (!fb) {
            s_err++;
            fail_streak++;
            /* 连续取帧失败通常意味着 DMA 被停住（VSYNC/EOF 溢出后驱动自恢复失败）。
             * 这里做有限次重建：3 次（约 12 秒）后重初始化摄像头，最多每 30 秒一次。 */
            int64_t now = esp_timer_get_time();
            if (fail_streak >= 3 && now - last_recover > 30LL * 1000000LL) {
                last_recover = now;
                fail_streak = 0;
                APP_LOGW(TAG, "连续取帧失败，重建摄像头");
                camera_hal_recover();
            } else {
                APP_LOGW(TAG, "取帧失败 (连续 %d 次)", fail_streak);
            }
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }

        fail_streak = 0;
        last_frame_us = esp_timer_get_time();
        s_captured++;

        /* 没有客户端就不编码：软件 JPEG 是整条链路最贵的操作，
         * 空闲时省下来的 CPU 直接让给采集与串口转发。 */
        if (!s_client) {
            esp_camera_fb_return(fb);
            win_count++;
            int64_t el0 = last_frame_us - win_start;
            if (el0 >= 1000000) {
                s_fps_actual = (float)win_count * 1000000.0f / (float)el0;
                app_state_set_fps(s_fps_actual);
                win_count = 0;
                win_start = esp_timer_get_time();
            }
            uint16_t fps0 = s_fps ? s_fps : 15;
            TickType_t p0 = pdMS_TO_TICKS(1000 / fps0);
            vTaskDelayUntil(&last, p0 ? p0 : 1);
            continue;
        }

        int64_t t_enc = esp_timer_get_time();
        size_t n = encode_frame(fb);
        int64_t enc_us = esp_timer_get_time() - t_enc;
        esp_camera_fb_return(fb);

        if (n == 0) {
            s_err++;
            app_state_inc_send_err();
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }
        s_encoded++;

        /* 首帧日志：直接回答"软件 JPEG 到底能不能扛住配置帧率"这个问题 */
        if (!first_encoded) {
            first_encoded = true;
            int enc_ms = (int)(enc_us / 1000);
            int budget_ms = 1000 / (s_fps ? s_fps : 15);
            APP_LOGI(TAG, "首帧 JPEG %u 字节，编码耗时 %d ms（预算 %d ms）",
                     (unsigned)n, enc_ms, budget_ms);
            if (enc_ms > budget_ms) {
                /* 不悄悄降级：把"做不到"说清楚，由用户决定降分辨率还是降帧率 */
                APP_LOGW(TAG, "编码 %d ms 超出 %u fps 的 %d ms 预算，实际上限约 %d fps；"
                              "可降低帧尺寸（Kconfig 摄像头）或把目标帧率调到该值",
                         enc_ms, (unsigned)s_fps, budget_ms,
                         enc_ms > 0 ? 1000 / (enc_ms + 2) : s_fps);
            }
        }

        uint32_t now_boot = app_state_boot_ms();
        uint32_t now_unix = (uint32_t)app_state_unix_ms();

        xSemaphoreTake(s_slot_lock, portMAX_DELAY);
        if (s_ready_valid) {
            s_drop++;
            app_state_inc_drop();
        }
        memcpy(s_ready.buf, s_enc_buf, n);
        s_ready.len     = n;
        s_ready.seq     = ++s_seq;
        s_ready.boot_ms = now_boot;
        s_ready.unix_ms = now_unix;
        s_ready_valid   = true;
        xSemaphoreGive(s_slot_lock);

        xSemaphoreGive(s_frame_sig);

        win_count++;
        int64_t el = esp_timer_get_time() - win_start;
        if (el >= 1000000) {
            s_fps_actual = (float)win_count * 1000000.0f / (float)el;
            app_state_set_fps(s_fps_actual);
            win_count = 0;
            win_start = esp_timer_get_time();
        }

        uint16_t fps = s_fps ? s_fps : 15;
        TickType_t period = pdMS_TO_TICKS(1000 / fps);
        if (period < 1) period = 1;
        vTaskDelayUntil(&last, period);
    }
    vTaskDelete(NULL);
}

/* ---------------- 发送 ---------------- */
static int send_all(int fd, const uint8_t *buf, size_t len)
{
    size_t off = 0;
    while (off < len) {
        int n = send(fd, buf + off, len - off, 0);
        if (n <= 0) {
            return -1;
        }
        off += (size_t)n;
    }
    return 0;
}

static void build_header(uint8_t *h, const frame_slot_t *f)
{
    h[0] = (uint8_t)(VIDEO_MAGIC & 0xFF);
    h[1] = (uint8_t)(VIDEO_MAGIC >> 8);
    h[2] = VIDEO_VERSION;
    camera_info_t info;
    camera_hal_info(&info);
    uint8_t flags = 0;
    if (f->unix_ms) flags |= VIDEO_FLAG_UNIX_VALID;
    if (info.hw_jpeg) flags |= VIDEO_FLAG_HW_JPEG;
    h[3] = flags;
    for (int i = 0; i < 4; i++) h[4 + i]  = (uint8_t)(f->seq >> (8 * i));
    for (int i = 0; i < 4; i++) h[8 + i]  = (uint8_t)(f->boot_ms >> (8 * i));
    for (int i = 0; i < 4; i++) h[12 + i] = (uint8_t)(f->unix_ms >> (8 * i));
    for (int i = 0; i < 4; i++) h[16 + i] = (uint8_t)((uint32_t)f->len >> (8 * i));
    uint16_t crc = proto_crc16(h, 20);
    h[20] = (uint8_t)(crc & 0xFF);
    h[21] = (uint8_t)(crc >> 8);
    h[22] = 0;
    h[23] = 0;
}

static void serve_client(int fd)
{
    int one = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    struct timeval tv = { .tv_sec = TX_TIMEOUT_MS / 1000, .tv_usec = (TX_TIMEOUT_MS % 1000) * 1000 };
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    s_client = true;
    app_state_set_video_client(true);
    APP_LOGI(TAG, "视频客户端接入");

    uint8_t hdr[VIDEO_HDR_LEN];
    while (s_run) {
        if (xSemaphoreTake(s_frame_sig, pdMS_TO_TICKS(1000)) != pdTRUE) {
            continue;                       /* 无新帧，继续等（同时能及时感知断链） */
        }
        frame_slot_t f;
        bool has_frame = false;
        xSemaphoreTake(s_slot_lock, portMAX_DELAY);
        if (s_ready_valid) {
            f = s_ready;
            memcpy(s_tx_buf, s_ready.buf, s_ready.len);
            s_ready_valid = false;
            has_frame = true;
        }
        xSemaphoreGive(s_slot_lock);
        if (!has_frame) {
            continue;                       /* 槽位已被上一轮取走，不能发残留旧帧 */
        }

        build_header(hdr, &f);
        if (send_all(fd, hdr, VIDEO_HDR_LEN) != 0 || send_all(fd, s_tx_buf, f.len) != 0) {
            s_err++;
            app_state_inc_send_err();
            APP_LOGW(TAG, "发送失败，断开客户端");
            break;
        }
        s_sent++;
        app_state_inc_frames_sent();
    }

    close(fd);
    s_client = false;
    app_state_set_video_client(false);
    APP_LOGI(TAG, "视频客户端断开");
}

static void video_task(void *arg)
{
    uint32_t backoff = 1000;

    while (s_run) {
        /* 取目标快照：配网可能在任意时刻改 host/port（E-063）。 */
        char host[16];
        uint16_t port;
        xSemaphoreTake(s_target_lock, portMAX_DELAY);
        snprintf(host, sizeof(host), "%s", s_host);
        port = s_port;
        xSemaphoreGive(s_target_lock);

        int fd = net_conn_connect(host, port, 3000);
        if (fd < 0) {
            APP_LOGW(TAG, "连接上位机视频端口 %s:%u 失败，%u ms 后重试",
                     host, (unsigned)port, (unsigned)backoff);
            vTaskDelay(pdMS_TO_TICKS(backoff));
            backoff = (backoff * 2 > 15000) ? 15000 : backoff * 2;
            continue;
        }

        backoff = 1000;
        APP_LOGI(TAG, "已连接上位机视频端口 %s:%u", host, (unsigned)port);
        s_vfd = fd;
        serve_client(fd);
        s_vfd = -1;

        APP_LOGW(TAG, "视频通道断开，1 s 后重连");
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
    vTaskDelete(NULL);
}

/* ---------------- 对外 ---------------- */
esp_err_t video_srv_start(const char *host_ip, uint16_t port, uint16_t fps)
{
    if (!host_ip || !host_ip[0]) {
        APP_LOGE(TAG, "未配置上位机 IP，视频通道无法启动");
        return ESP_ERR_INVALID_ARG;
    }
    snprintf(s_host, sizeof(s_host), "%s", host_ip);
    s_port = port;
    s_fps  = fps ? fps : 15;
    s_run  = true;

    s_slot_lock = xSemaphoreCreateMutex();
    s_frame_sig = xSemaphoreCreateBinary();
    if (!s_target_lock) s_target_lock = xSemaphoreCreateMutex();
    if (!s_slot_lock || !s_frame_sig || !s_target_lock) return ESP_ERR_NO_MEM;

    s_enc_buf   = heap_caps_malloc(JPEG_CAP_MAX, MALLOC_CAP_SPIRAM);
    s_tx_buf    = heap_caps_malloc(JPEG_CAP_MAX, MALLOC_CAP_SPIRAM);
    s_ready.buf = heap_caps_malloc(JPEG_CAP_MAX, MALLOC_CAP_SPIRAM);
    if (!s_enc_buf || !s_tx_buf || !s_ready.buf) {
        APP_LOGE(TAG, "PSRAM 分配失败");
        return ESP_ERR_NO_MEM;
    }

    if (camera_hal_ready()) {
        if (xTaskCreatePinnedToCore(capture_task, "cam_cap", 6144, NULL, 7, NULL, 1) != pdPASS) {
            return ESP_ERR_NO_MEM;
        }
    } else {
        /* 摄像头不可用时不要起采集任务：esp_camera_fb_get() 会阻塞 4s 并刷日志，
         * 既拖慢启动也让真正的问题被噪声淹没。 */
        APP_LOGW(TAG, "摄像头未就绪，跳过采集任务（仅保留视频端口监听）");
    }
    if (xTaskCreatePinnedToCore(video_task, "cam_tx", 5120, NULL, 5, NULL, 0) != pdPASS) {
        return ESP_ERR_NO_MEM;
    }
    app_state_set_cfg_fps(s_fps);      /* 遥测里的「配置 FPS」与实际采集节拍保持一致 */
    APP_LOGI(TAG, "启动完成 fps=%u", s_fps);
    return ESP_OK;
}

void video_srv_set_fps(uint16_t fps)
{
    if (fps < 1) fps = 1;
    if (fps > 30) fps = 30;
    s_fps = fps;
    app_state_set_cfg_fps(fps);
    APP_LOGI(TAG, "统一帧率调整为 %u", fps);
}

bool video_srv_client_connected(void)
{
    return s_client;
}

void video_srv_stats(video_srv_stats_t *out)
{
    if (!out) return;
    out->fps_actual = s_fps_actual;
    out->captured   = s_captured;
    out->encoded    = s_encoded;
    out->sent       = s_sent;
    out->drop       = s_drop;
    out->err        = s_err;
    out->client     = s_client;
}

void video_srv_set_target(const char *host_ip, uint16_t port)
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
        /* 视频通道还没启动：此时无并发，直接写。 */
        changed = (strcmp(s_host, host_ip) != 0 || s_port != port);
        if (changed) {
            snprintf(s_host, sizeof(s_host), "%s", host_ip);
            s_port = port;
        }
    }
    if (!changed) return;

    APP_LOGI(TAG, "配网更新视频目标 -> %s:%u（无需重启）", s_host, (unsigned)s_port);

    /* 只 shutdown 唤醒阻塞的 send()，close 仍由 serve_client 尾部负责 */
    int fd = s_vfd;
    if (fd >= 0) shutdown(fd, SHUT_RDWR);
}
