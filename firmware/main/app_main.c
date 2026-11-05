/*
 * 灶台视觉温控系统 —— 摄像头节点入口 (ESP32-S3-CAM)
 *
 * 本固件只做一件事：采集 → JPEG 编码 → 通过视频通道发给上位机。
 * 温控串口、调火/关火、设备网络配置由 firmware_heater（ESP32）承担，
 * 两者共用 shared_components 里的协议与控制通道，靠 HELLO 的 CAPS 区分身份。
 *
 * 控制通道仍然保留：摄像头节点需要它接收配置（WiFi / 端口 / 画质）、
 * 时间同步与固件版本上报，只是不响应调火与串口指令。
 */
#include <stdio.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_task_wdt.h"
#include "esp_timer.h"
#include "esp_attr.h"
#include "esp_heap_caps.h"
#include "nvs_flash.h"
#include "sdkconfig.h"

#include "app_config.h"
#include "app_state.h"
#include "camera_hal.h"
#include "video_srv.h"
#include "ctrl_srv.h"
#include "wifi_mgr.h"
#include "ble_prov.h"

static const char *TAG = "cam";

/* ------------------------------------------------------------------
 * 启动阶段打点（RTC 保留内存）
 *
 * 崩溃后串口往往来不及输出，重启循环时更难定位。这里把"当前走到第几步"
 * 写进 RTC_NOINIT 段：软件复位不会清零，下次启动就能报出上一次停在哪里。
 * ------------------------------------------------------------------ */
#define BOOT_STAGE_MAGIC 0x53544F56u   /* "STOV" */

RTC_NOINIT_ATTR static uint32_t s_stage_magic;
RTC_NOINIT_ATTR static uint32_t s_stage_last;

enum {
    STAGE_BOOT = 1,
    STAGE_NVS,
    STAGE_STATE_CFG,
    STAGE_CAMERA,
    STAGE_NET,
    STAGE_CTRL,
    STAGE_VIDEO,
    STAGE_WIFI,
    STAGE_READY,
};

static const char *stage_name(uint32_t s)
{
    switch (s) {
    case STAGE_BOOT:      return "入口";
    case STAGE_NVS:       return "NVS 初始化";
    case STAGE_STATE_CFG: return "状态/配置加载";
    case STAGE_CAMERA:    return "摄像头";
    case STAGE_NET:       return "网络栈";
    case STAGE_CTRL:      return "控制通道";
    case STAGE_VIDEO:     return "视频通道";
    case STAGE_WIFI:      return "WiFi";
    case STAGE_READY:     return "初始化完成";
    default:              return "未知";
    }
}

static void stage_set(uint32_t s)
{
    s_stage_last = s;
}

static const char *reset_reason_name(esp_reset_reason_t r)
{
    switch (r) {
    case ESP_RST_POWERON:  return "上电";
    case ESP_RST_EXT:      return "外部复位";
    case ESP_RST_SW:       return "软件重启(esp_restart)";
    case ESP_RST_PANIC:    return "异常/panic";
    case ESP_RST_INT_WDT:  return "中断看门狗";
    case ESP_RST_TASK_WDT: return "任务看门狗";
    case ESP_RST_WDT:      return "其它看门狗";
    case ESP_RST_BROWNOUT: return "欠压";
    case ESP_RST_SDIO:     return "SDIO";
    default:               return "未知";
    }
}

static volatile bool s_stop_ble;

static void prov_start_task(void *arg)
{
    /* 蓝牙协议栈初始化耗时较长，放到独立任务，避免阻塞 WiFi 事件回调 */
    vTaskDelay(pdMS_TO_TICKS(200));
    ble_prov_start();
    vTaskDelete(NULL);
}

static void on_need_prov(void)
{
    static bool spawned;
    if (spawned) return;
    spawned = true;
    if (xTaskCreate(prov_start_task, "ble_prov", 8192, NULL, 3, NULL) != pdPASS) {
        APP_LOGE(TAG, "蓝牙配网任务创建失败");
    }
}

static void on_wifi_connected(void)
{
    s_stop_ble = true;      /* 由 app_main 安全地回收协议栈 */
}

static esp_err_t init_nvs(void)
{
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_LOGW(TAG, "NVS 需要擦除重建");
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    return err;
}

/* ------------------------------------------------------------------
 * 心跳日志：每 5 秒一行，回答"设备是空闲还是卡死"
 *
 * 没有客户端接入时视频不编码，串口自然一片安静——
 * 这种"健康但无声"与"任务卡死"在现象上无法区分。心跳把关键计数器
 * 打出来，任何一段不再变化就能立刻定位是哪条链路停了。
 * ------------------------------------------------------------------ */
static void log_heartbeat(void)
{
    app_state_t st;
    app_state_get(&st);
    video_srv_stats_t vs;
    video_srv_stats(&vs);

    uint32_t internal = (uint32_t)heap_caps_get_free_size(MALLOC_CAP_INTERNAL);
    uint32_t psram    = (uint32_t)heap_caps_get_free_size(MALLOC_CAP_SPIRAM);

    ESP_LOGI(TAG,
             "心跳 %us | WiFi %s %s %ddBm | 主机 %s | 视频%s | "
             "FPS %u/%.1f | 采集 %u 编码 %u 发送 %u 丢弃 %u 错误 %u | "
             "堆 内部%uK PSRAM%uK",
             (unsigned)(st.uptime_ms / 1000),
             st.wifi_connected ? (st.ssid[0] ? st.ssid : "已连接") : "未连接",
             st.ip[0] ? st.ip : "-", st.rssi,
             st.host_online ? "在线" : "离线",
             vs.client ? "客户端已接入" : "无客户端",
             (unsigned)st.cfg_fps, vs.fps_actual,
             (unsigned)vs.captured, (unsigned)vs.encoded, (unsigned)vs.sent,
             (unsigned)vs.drop, (unsigned)vs.err,
             (unsigned)(internal / 1024), (unsigned)(psram / 1024));
}

void app_main(void)
{
    bool prev_unfinished = (s_stage_magic == BOOT_STAGE_MAGIC) && (s_stage_last != STAGE_READY);
    uint32_t prev_stage = s_stage_last;
    s_stage_magic = BOOT_STAGE_MAGIC;
    stage_set(STAGE_BOOT);

    ESP_LOGI(TAG, "==== 灶台视觉系统 · 摄像头节点 fw %d.%d.%d ====",
             APP_FW_MAJOR, APP_FW_MINOR, APP_FW_PATCH);
    ESP_LOGI(TAG, "复位原因: %s", reset_reason_name(esp_reset_reason()));
    if (prev_unfinished) {
        ESP_LOGW(TAG, "上次启动未完成，最后停在阶段 %u（%s）",
                 (unsigned)prev_stage, stage_name(prev_stage));
    }

    stage_set(STAGE_NVS);
    ESP_ERROR_CHECK(init_nvs());

    stage_set(STAGE_STATE_CFG);
    ESP_ERROR_CHECK(app_state_init());
    ESP_ERROR_CHECK(app_config_init());

    app_config_t cfg;
    app_config_snapshot(&cfg);

    APP_LOGI(TAG, "视频口 %u / 控制口 %u / 目标帧率 %u FPS",
             cfg.video_port, cfg.ctrl_port, cfg.fps);

    if (cfg.ctrl_port != CONFIG_APP_CTRL_PORT || cfg.video_port != CONFIG_APP_VIDEO_PORT) {
        APP_LOGW(TAG, "端口来自 NVS（%u/%u），与编译默认值（%u/%u）不同；"
                 "若要以编译值为准请执行 idf.py erase-flash 后重新烧录",
                 cfg.ctrl_port, cfg.video_port,
                 CONFIG_APP_CTRL_PORT, CONFIG_APP_VIDEO_PORT);
    }

    /* 摄像头 —— 唯一的外设。失败也要把控制通道拉起来，
     * 否则上位机连"这台摄像头节点在线但没画面"都看不到。 */
    stage_set(STAGE_CAMERA);
    if (camera_hal_init() != ESP_OK) {
        APP_LOGW(TAG, "摄像头不可用，仅保留控制通道");
    }

    /* 网络栈 —— 必须早于任何 socket（E-014） */
    stage_set(STAGE_NET);
    wifi_mgr_cfg_t wc = {
        .ssid = cfg.wifi_ssid,
        .pass = cfg.wifi_pass,
        .max_retry = CONFIG_APP_WIFI_MAX_RETRY,
        .slow_retry_ms = (uint32_t)CONFIG_APP_WIFI_RETRY_SLOW_SEC * 1000u,
        .on_need_prov = on_need_prov,
        .on_connected = on_wifi_connected,
    };
    bool net_ok = (wifi_mgr_init(&wc) == ESP_OK);
    if (!net_ok) {
        APP_LOGE(TAG, "网络栈初始化失败，跳过通道（否则 socket() 会 panic）");
    }

    stage_set(STAGE_WIFI);
    if (cfg.wifi_ssid[0] == '\0') {
        APP_LOGW(TAG, "未配置 WiFi，直接进入蓝牙配网");
#if CONFIG_APP_BLE_PROV_ENABLE
        on_need_prov();
#endif
    } else if (net_ok) {
        wifi_mgr_connect(cfg.wifi_ssid, cfg.wifi_pass);
    }

    APP_LOGI(TAG, "初始化完成，进入主循环");
    stage_set(STAGE_READY);

    uint32_t hb_tick = 0;
    bool link_started = false;
    while (true) {
        vTaskDelay(pdMS_TO_TICKS(500));
        if (s_stop_ble && ble_prov_active()) {
            ble_prov_stop();
        }
        s_stop_ble = false;

        /* 拿到 IP 后才发起连接：设备是客户端（E-023） */
        if (!link_started && net_ok) {
            app_state_t st;
            app_state_get(&st);
            if (st.ip[0]) {
                link_started = true;
                APP_LOGI(TAG, "本机 IP %s，开始连接上位机 %s（控制 %u / 视频 %u）",
                         st.ip, cfg.host_ip, cfg.ctrl_port, cfg.video_port);

                stage_set(STAGE_CTRL);
                if (ctrl_srv_start(cfg.host_ip, cfg.ctrl_port) != ESP_OK) {
                    APP_LOGE(TAG, "控制通道启动失败（检查上位机 IP 配置 host=%s）", cfg.host_ip);
                }
                stage_set(STAGE_VIDEO);
                if (video_srv_start(cfg.host_ip, cfg.video_port, cfg.fps) != ESP_OK) {
                    APP_LOGE(TAG, "视频通道启动失败");
                }
            }
        }

        if (++hb_tick >= 10) {
            hb_tick = 0;
            log_heartbeat();
        }
    }
}
