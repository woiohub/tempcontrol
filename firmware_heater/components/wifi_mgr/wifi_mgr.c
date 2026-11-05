#include "wifi_mgr.h"
#include "app_state.h"

#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/timers.h"
#include "esp_wifi.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "esp_check.h"
#include "esp_log.h"
#include "lwip/ip_addr.h"

static const char *TAG = "wifi";

static wifi_mgr_cfg_t s_cfg;
static char           s_ssid[33];      /* 当前生效的 SSID 副本 */
static char           s_pass[65];
static volatile bool  s_connected;
static volatile int   s_fail;
static volatile bool  s_prov_notified;
static volatile bool  s_configured;    /* 是否已写入凭据（决定 STA_START 时是否建链） */
static TimerHandle_t  s_slow_timer;
static esp_netif_t   *s_netif;

static void slow_reconnect_cb(TimerHandle_t t)
{
    (void)t;
    if (s_ssid[0] && !s_connected) {
        ESP_LOGI(TAG, "慢速重试连接");
        esp_wifi_connect();
    }
}

static void notify_state(void)
{
    char ip[16] = {0};
    wifi_mgr_ip(ip, sizeof(ip));
    app_state_set_wifi(s_connected, ip, s_ssid, wifi_mgr_rssi());
}

static void event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        /* 只有真正写入过凭据才建链。wifi_mgr_init() 只把驱动拉起来，
         * 此时若用空/陈旧配置去连，会快速攒满失败计数并误触发配网。 */
        if (s_configured) {
            esp_wifi_connect();
        } else {
            ESP_LOGI(TAG, "STA 已就绪，等待凭据（未配置 WiFi 时进入配网）");
        }

    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        s_connected = false;
        s_fail++;
        notify_state();
        ESP_LOGW(TAG, "断开 (%d/%d)", s_fail, s_cfg.max_retry);

        if (s_fail >= s_cfg.max_retry) {
            if (!s_prov_notified && s_cfg.on_need_prov) {
                s_prov_notified = true;
                APP_LOGW(TAG, "连续 %d 次连接失败，进入蓝牙配网", s_fail);
                s_cfg.on_need_prov();
            }
            /* 配网期间保持低速重试，避免占满空口 */
            if (s_slow_timer) {
                xTimerStart(s_slow_timer, 0);
            }
        } else {
            esp_wifi_connect();
        }

    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *ev = (ip_event_got_ip_t *)data;
        s_connected = true;
        s_fail = 0;
        s_prov_notified = false;
        if (s_slow_timer) {
            xTimerStop(s_slow_timer, 0);
        }
        notify_state();
        APP_LOGI(TAG, "已连接 " IPSTR, IP2STR(&ev->ip_info.ip));
        if (s_cfg.on_connected) {
            s_cfg.on_connected();
        }
    }
}

esp_err_t wifi_mgr_init(const wifi_mgr_cfg_t *cfg)
{
    if (!cfg) {
        return ESP_ERR_INVALID_ARG;
    }

    s_cfg = *cfg;
    /* cfg->ssid 来自调用方的栈上配置快照，这里必须复制后指回静态区，
     * 否则事件回调里读到的可能是已失效的内存。 */
    if (cfg->ssid) {
        strncpy(s_ssid, cfg->ssid, sizeof(s_ssid) - 1);
    } else {
        s_ssid[0] = '\0';
    }
    s_ssid[sizeof(s_ssid) - 1] = '\0';
    if (cfg->pass) {
        strncpy(s_pass, cfg->pass, sizeof(s_pass) - 1);
    } else {
        s_pass[0] = '\0';
    }
    s_pass[sizeof(s_pass) - 1] = '\0';
    s_cfg.ssid = s_ssid;
    s_cfg.pass = s_pass;

    /* 1) lwIP：这一步创建 tcpip 线程与其 mbox，是 socket() 的前置条件 */
    esp_err_t err = esp_netif_init();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        APP_LOGE(TAG, "esp_netif_init 失败 0x%x", err);
        return err;
    }

    err = esp_event_loop_create_default();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        APP_LOGE(TAG, "事件循环创建失败 0x%x", err);
        return err;
    }

    if (!s_netif) {
        s_netif = esp_netif_create_default_wifi_sta();
    }
    ESP_RETURN_ON_FALSE(s_netif != NULL, ESP_FAIL, TAG, "netif create");

    /* 2) WiFi 驱动（不建链） */
    wifi_init_config_t ic = WIFI_INIT_CONFIG_DEFAULT();
    ESP_RETURN_ON_ERROR(esp_wifi_init(&ic), TAG, "wifi init");

    ESP_RETURN_ON_ERROR(esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID,
                                                            event_handler, NULL, NULL),
                        TAG, "wifi evt");
    ESP_RETURN_ON_ERROR(esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP,
                                                            event_handler, NULL, NULL),
                        TAG, "ip evt");

    ESP_RETURN_ON_ERROR(esp_wifi_set_mode(WIFI_MODE_STA), TAG, "mode");
    ESP_RETURN_ON_ERROR(esp_wifi_start(), TAG, "start");

    /* 低延迟关键：关闭 modem sleep */
    ESP_RETURN_ON_ERROR(esp_wifi_set_ps(WIFI_PS_NONE), TAG, "ps");

    if (!s_slow_timer) {
        s_slow_timer = xTimerCreate("wifi_slow", pdMS_TO_TICKS(cfg->slow_retry_ms),
                                    pdTRUE, NULL, slow_reconnect_cb);
    }

    APP_LOGI(TAG, "网络栈就绪（SSID='%s'，重试阈值=%d）", s_ssid, s_cfg.max_retry);
    return ESP_OK;
}

esp_err_t wifi_mgr_connect(const char *ssid, const char *pass)
{
    if (!ssid || !ssid[0]) {
        return ESP_ERR_INVALID_ARG;
    }

    wifi_config_t wc;
    memset(&wc, 0, sizeof(wc));
    strncpy((char *)wc.sta.ssid, ssid, sizeof(wc.sta.ssid) - 1);
    strncpy((char *)wc.sta.password, pass ? pass : "", sizeof(wc.sta.password) - 1);
    wc.sta.threshold.authmode = WIFI_AUTH_OPEN;   /* 兼容开放网络，实际以 AP 为准 */

    bool was_connected = s_connected;
    s_connected = false;
    s_fail = 0;
    s_prov_notified = false;
    strncpy(s_ssid, ssid, sizeof(s_ssid) - 1);
    s_ssid[sizeof(s_ssid) - 1] = '\0';
    if (pass) {
        strncpy(s_pass, pass, sizeof(s_pass) - 1);
        s_pass[sizeof(s_pass) - 1] = '\0';
    } else {
        s_pass[0] = '\0';
    }

    ESP_RETURN_ON_ERROR(esp_wifi_set_config(WIFI_IF_STA, &wc), TAG, "set config");

    s_configured = true;        /* 此后 STA_START / 重连才会真正建链 */
    if (was_connected) {
        esp_wifi_disconnect();  /* 换 AP 时先断开；未连接则不必调 */
    }
    esp_err_t err = esp_wifi_connect();
    if (err != ESP_OK && err != ESP_ERR_WIFI_CONN) {
        APP_LOGE(TAG, "发起连接失败 0x%x", err);
        return err;
    }
    APP_LOGI(TAG, "连接 WiFi '%s'", ssid);
    return ESP_OK;
}

bool wifi_mgr_connected(void)
{
    return s_connected;
}

int8_t wifi_mgr_rssi(void)
{
    wifi_ap_record_t rec;
    if (esp_wifi_sta_get_ap_info(&rec) == ESP_OK) {
        return rec.rssi;
    }
    return 0;
}

void wifi_mgr_ip(char *out, size_t cap)
{
    if (!out || cap == 0) return;
    out[0] = '\0';
    if (!s_netif) return;
    esp_netif_ip_info_t ip;
    if (esp_netif_get_ip_info(s_netif, &ip) == ESP_OK && ip.ip.addr != 0) {
        snprintf(out, cap, IPSTR, IP2STR(&ip.ip));
    }
}
