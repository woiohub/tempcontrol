/*
 * app_state —— 全设备唯一运行时状态 + 日志环形缓冲 + 事件广播
 *
 * 生产者：heater / wifi_mgr / ble_prov（本节点无摄像头）
 * 消费者：ctrl_srv（组遥测、推日志、推事件）
 * 所有访问经内部互斥保护，调用者只拿快照。
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include "esp_err.h"
#include "sdkconfig.h"

#define APP_LOG_MODULE_LEN 12
#define APP_LOG_MSG_LEN    96

typedef struct {
    uint32_t seq;
    uint32_t uptime_ms;
    uint8_t  level;                 /* 0=E 1=W 2=I 3=D */
    char     module[APP_LOG_MODULE_LEN];
    char     msg[APP_LOG_MSG_LEN];
} app_log_item_t;

typedef struct {
    /* 温控 */
    int16_t  temp_raw;              /* 温度原始值，单位由 temp_src 决定 */
    uint8_t  temp_src;              /* HEATER_TEMP_SRC_*：0=无 1=模块直给 2=NTC ADC */
    bool     temp_valid;
    uint8_t  flame;                 /* byte6 原值（实测恒 0，语义由上位机决定） */
    uint8_t  level;                 /* byte2 原值 0x00/0x01/0x09/0x0E */
    uint32_t uart_err;
    /* 链路 */
    bool     wifi_connected;
    bool     host_online;
    bool     ble_active;
    int8_t   rssi;
    char     ip[16];
    char     ssid[33];
    /* 时间 */
    uint32_t uptime_ms;
    uint32_t boot_ms;
    uint32_t unix_ms;
    bool     time_synced;
} app_state_t;

esp_err_t app_state_init(void);

void app_state_get(app_state_t *out);

/* 单项更新（内部加锁） */
void app_state_set_temp(int16_t raw, uint8_t src, bool valid);
void app_state_set_flame(uint8_t flame);
void app_state_set_level(uint8_t level);
void app_state_inc_uart_err(void);
void app_state_set_wifi(bool connected, const char *ip, const char *ssid, int8_t rssi);
void app_state_set_host_online(bool online);
void app_state_set_ble(bool active);

/* 时间同步：用上位机时间校准本地 unix_ms 偏移 */
void     app_state_time_sync(uint64_t host_unix_ms);
uint64_t app_state_unix_ms(void);
uint32_t app_state_boot_ms(void);   /* 单调时钟，用于遥测时间戳 */

/* ---------------- 日志 ---------------- */
void app_log_push(uint8_t level, const char *module, const char *fmt, ...) __attribute__((format(printf, 3, 4)));

/* 取出 seq 之后的新日志，最多 max 条；返回实际条数 */
int  app_log_drain(uint32_t since_seq, app_log_item_t *out, int max, uint32_t *next_seq);

/* ---------------- 事件 ---------------- */
#define APP_EVENT_F_LEVEL   (1u << 0)
#define APP_EVENT_F_FLAME   (1u << 1)
#define APP_EVENT_F_CFG     (1u << 2)
#define APP_EVENT_F_BLE     (1u << 3)
#define APP_EVENT_F_WIFI    (1u << 4)

void     app_event_raise(uint32_t flags);
uint32_t app_event_take(void);      /* 读取并清零 */

#define LOG_LEVEL_E 0
#define LOG_LEVEL_W 1
#define LOG_LEVEL_I 2
#define LOG_LEVEL_D 3

#define APP_LOGE(mod, fmt, ...) do { app_log_push(LOG_LEVEL_E, mod, fmt, ##__VA_ARGS__); } while (0)
#define APP_LOGW(mod, fmt, ...) do { app_log_push(LOG_LEVEL_W, mod, fmt, ##__VA_ARGS__); } while (0)
#define APP_LOGI(mod, fmt, ...) do { app_log_push(LOG_LEVEL_I, mod, fmt, ##__VA_ARGS__); } while (0)
#define APP_LOGD(mod, fmt, ...) do { app_log_push(LOG_LEVEL_D, mod, fmt, ##__VA_ARGS__); } while (0)
