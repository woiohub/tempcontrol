/*
 * wifi_mgr —— 网络栈引导 + STA 连接管理 + 失败计数触发的配网回调
 *
 * 职责边界（v1.2 起拆成两步）：
 *   wifi_mgr_init()    只把 lwIP/WiFi 协议栈拉起来，不连接任何 AP。
 *                      **必须在创建任何 socket 之前调用**：lwIP 的 tcpip 线程
 *                      由 esp_netif_init() 创建，未初始化就 socket() 会在
 *                      tcpip_send_msg_wait_sem 里断言 "Invalid mbox" 并 panic。
 *   wifi_mgr_connect() 设置凭据并连接；配网写入后同样走这里。
 *
 * 关闭省电（WIFI_PS_NONE）是低延迟的前提，不可省略。
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include "esp_err.h"

typedef void (*wifi_need_prov_cb_t)(void);
typedef void (*wifi_connected_cb_t)(void);

typedef struct {
    const char *ssid;              /* 仅用于日志与初始连接，可为空（等待配网） */
    const char *pass;
    int         max_retry;         /* 连续失败多少次触发配网 */
    uint32_t    slow_retry_ms;     /* 配网期间的慢速重试间隔 */
    wifi_need_prov_cb_t on_need_prov;
    wifi_connected_cb_t on_connected;
} wifi_mgr_cfg_t;

/*
 * 初始化网络栈：esp_netif_init + 默认事件循环 + STA netif + esp_wifi_init，
 * 并启动 WiFi 驱动（此时尚未连接任何 AP）。
 * 成功返回后，socket()/bind()/listen() 可以安全调用。
 */
esp_err_t wifi_mgr_init(const wifi_mgr_cfg_t *cfg);

/* 设置凭据并连接。ssid 为空返回 ESP_ERR_INVALID_ARG（空凭据应走配网）。 */
esp_err_t wifi_mgr_connect(const char *ssid, const char *pass);

bool    wifi_mgr_connected(void);
int8_t  wifi_mgr_rssi(void);
/* 返回点分十进制字符串，未连接时返回空串 */
void    wifi_mgr_ip(char *out, size_t cap);
