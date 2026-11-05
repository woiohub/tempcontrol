#include "app_state.h"

#include <stdio.h>
#include <string.h>
#include <stdarg.h>
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "esp_timer.h"
#include "esp_log.h"

static const char *TAG = "state";

static app_state_t       s_st;
static SemaphoreHandle_t s_lock;

static app_log_item_t    s_log[CONFIG_APP_LOG_RING_SIZE];
static uint32_t          s_log_seq;      /* 已写入的最大 seq */
static volatile uint32_t s_events;

static int64_t           s_time_offset_us;   /* host_unix_ms*1000 - boot_us */
static bool              s_time_synced;

esp_err_t app_state_init(void)
{
    if (!s_lock) {
        s_lock = xSemaphoreCreateMutex();
        if (!s_lock) return ESP_ERR_NO_MEM;
    }
    memset(&s_st, 0, sizeof(s_st));
    memset(s_log, 0, sizeof(s_log));
    s_st.cfg_fps = CONFIG_APP_MASTER_FPS;
    s_st.time_synced = false;
    return ESP_OK;
}

void app_state_get(app_state_t *out)
{
    if (!out) return;
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_st.uptime_ms = (uint32_t)(esp_timer_get_time() / 1000);
    s_st.boot_ms   = s_st.uptime_ms;
    s_st.unix_ms   = s_time_synced ? (uint32_t)((esp_timer_get_time() + s_time_offset_us) / 1000) : 0;
    s_st.time_synced = s_time_synced;
    *out = s_st;
    xSemaphoreGive(s_lock);
}

void app_state_set_fps(float fps)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_st.fps_actual = fps;
    xSemaphoreGive(s_lock);
}

void app_state_set_cfg_fps(uint16_t fps)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_st.cfg_fps = fps;
    xSemaphoreGive(s_lock);
}

void app_state_inc_drop(void)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_st.drop_count++;
    xSemaphoreGive(s_lock);
}

void app_state_inc_send_err(void)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_st.send_err++;
    xSemaphoreGive(s_lock);
}

void app_state_inc_frames_sent(void)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_st.frames_sent++;
    xSemaphoreGive(s_lock);
}

void app_state_set_wifi(bool connected, const char *ip, const char *ssid, int8_t rssi)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (s_st.wifi_connected != connected) {
        s_events |= APP_EVENT_F_WIFI;
    }
    s_st.wifi_connected = connected;
    s_st.rssi = rssi;
    if (ip) {
        strncpy(s_st.ip, ip, sizeof(s_st.ip) - 1);
        s_st.ip[sizeof(s_st.ip) - 1] = '\0';
    }
    if (ssid) {
        strncpy(s_st.ssid, ssid, sizeof(s_st.ssid) - 1);
        s_st.ssid[sizeof(s_st.ssid) - 1] = '\0';
    }
    xSemaphoreGive(s_lock);
}

void app_state_set_host_online(bool online)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_st.host_online = online;
    xSemaphoreGive(s_lock);
}

void app_state_set_ble(bool active)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (s_st.ble_active != active) {
        s_events |= APP_EVENT_F_BLE;
    }
    s_st.ble_active = active;
    xSemaphoreGive(s_lock);
}

void app_state_set_video_client(bool connected)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_st.video_client = connected;
    xSemaphoreGive(s_lock);
}

/* ---------------- 时间 ---------------- */
void app_state_time_sync(uint64_t host_unix_ms)
{
    int64_t boot_us = esp_timer_get_time();
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_time_offset_us = (int64_t)(host_unix_ms * 1000ULL) - boot_us;
    s_time_synced = true;
    s_st.unix_ms = (uint32_t)host_unix_ms;
    s_st.time_synced = true;
    xSemaphoreGive(s_lock);
    ESP_LOGI(TAG, "时间已同步: unix_ms=%llu", (unsigned long long)host_unix_ms);
}

uint64_t app_state_unix_ms(void)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    bool synced = s_time_synced;
    int64_t off = s_time_offset_us;
    xSemaphoreGive(s_lock);
    if (!synced) return 0;
    return (uint64_t)((esp_timer_get_time() + off) / 1000);
}

uint32_t app_state_boot_ms(void)
{
    return (uint32_t)(esp_timer_get_time() / 1000);
}

/* ---------------- 日志 ---------------- */
void app_log_push(uint8_t level, const char *module, const char *fmt, ...)
{
    char buf[APP_LOG_MSG_LEN];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);

    /* 同时输出到串口，便于 bring-up */
    switch (level) {
    case LOG_LEVEL_E: ESP_LOGE(module, "%s", buf); break;
    case LOG_LEVEL_W: ESP_LOGW(module, "%s", buf); break;
    case LOG_LEVEL_D: ESP_LOGD(module, "%s", buf); break;
    default:          ESP_LOGI(module, "%s", buf); break;
    }

    if (!s_lock) return;
    xSemaphoreTake(s_lock, portMAX_DELAY);
    uint32_t slot = s_log_seq % CONFIG_APP_LOG_RING_SIZE;
    s_log[slot].seq       = s_log_seq;
    s_log[slot].uptime_ms = (uint32_t)(esp_timer_get_time() / 1000);
    s_log[slot].level     = level;
    snprintf(s_log[slot].module, sizeof(s_log[slot].module), "%s", module ? module : "-");
    snprintf(s_log[slot].msg, sizeof(s_log[slot].msg), "%s", buf);
    s_log_seq++;
    xSemaphoreGive(s_lock);
}

int app_log_drain(uint32_t since_seq, app_log_item_t *out, int max, uint32_t *next_seq)
{
    if (!out || max <= 0) return 0;
    xSemaphoreTake(s_lock, portMAX_DELAY);
    uint32_t total = s_log_seq;
    uint32_t oldest = (total > CONFIG_APP_LOG_RING_SIZE) ? (total - CONFIG_APP_LOG_RING_SIZE) : 0;
    uint32_t start = since_seq;
    if (start < oldest) start = oldest;   /* 丢掉的旧日志直接跳过 */
    int n = 0;
    for (uint32_t s = start; s < total && n < max; s++) {
        uint32_t slot = s % CONFIG_APP_LOG_RING_SIZE;
        if (s_log[slot].seq == s) {
            out[n++] = s_log[slot];
        }
    }
    if (next_seq) *next_seq = total;
    xSemaphoreGive(s_lock);
    return n;
}

/* ---------------- 事件 ---------------- */
void app_event_raise(uint32_t flags)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_events |= flags;
    xSemaphoreGive(s_lock);
}

uint32_t app_event_take(void)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    uint32_t v = s_events;
    s_events = 0;
    xSemaphoreGive(s_lock);
    return v;
}
