/*
 * 灶台温控节点入口 (ESP32-WROOM-32)
 *
 * 本固件只做一件事：读灶台温控模块的串口 → 原样上抛；收上位机指令 → 原样写回串口。
 * 另外负责本设备的网络配置（WiFi / 上位机 IP / 端口）与蓝牙配网。
 * 摄像头、视频通道、温度换算一律不在这里，见 ../firmware（ESP32-S3-CAM）。
 *
 * 设备是 TCP 客户端：上电拿到 IP 后主动连上位机的控制端口，断开自动重连。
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
#include "driver/gpio.h"

#include "app_config.h"
#include "app_state.h"
#include "heater.h"
#include "ctrl_srv.h"
#include "wifi_mgr.h"
#include "ble_prov.h"

static const char *TAG = "heat";

/* ------------------------------------------------------------------
 * 启动阶段打点（RTC 保留内存）
 *
 * 崩溃后串口往往来不及输出，重启循环时更难定位。这里把"当前走到第几步"
 * 写进 RTC_NOINIT 段：软件复位不会清零，下次启动就能报出上一次停在哪里。
 * ------------------------------------------------------------------ */
#define BOOT_STAGE_MAGIC 0x48454154u   /* "HEAT" */

RTC_NOINIT_ATTR static uint32_t s_stage_magic;
RTC_NOINIT_ATTR static uint32_t s_stage_last;

enum {
    STAGE_BOOT = 1,
    STAGE_NVS,
    STAGE_STATE_CFG,
    STAGE_HEATER,
    STAGE_NET,
    STAGE_CTRL,
    STAGE_WIFI,
    STAGE_READY,
};

static const char *stage_name(uint32_t s)
{
    switch (s) {
    case STAGE_BOOT:      return "入口";
    case STAGE_NVS:       return "NVS 初始化";
    case STAGE_STATE_CFG: return "状态/配置加载";
    case STAGE_HEATER:    return "灶台串口";
    case STAGE_NET:       return "网络栈";
    case STAGE_CTRL:      return "控制通道";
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

static volatile bool s_stop_ble;         /* WiFi 失败路径：连上 AP 后回收 BLE */
static volatile bool s_prov_starting;    /* 防止并发重复起 NimBLE */
static volatile bool s_prov_hold;        /* 自动兜底触发：保持模式，最长到 HOLD_SEC */
static int64_t       s_prov_hold_until_us;   /* 0 = 不自动回收 */
static int64_t       s_disconnect_since_us;
static bool          s_host_timeout_fired;   /* 一次失联周期只自动触发一次 */
static uint32_t      s_link_ok_ticks;        /* 保持模式期间「连续在线」的 500 ms 拍数 */

static void prov_hold_arm(void)
{
    s_prov_hold = true;
    s_stop_ble = false;                 /* 抵消之前 WiFi 连上事件排队的关闭请求 */
    s_link_ok_ticks = 0;               /* 新一轮保持，重新做在线防抖 */
    int64_t hold_us = (int64_t)CONFIG_APP_PROV_HOLD_SEC * 1000000LL;
    s_prov_hold_until_us = hold_us > 0 ? esp_timer_get_time() + hold_us : 0;
}

static void prov_start_task(void *arg)
{
    /* 蓝牙协议栈初始化耗时较长，放到独立任务，避免阻塞 WiFi 事件回调 */
    (void)arg;
    vTaskDelay(pdMS_TO_TICKS(200));
    esp_err_t err = ble_prov_start();
    if (err != ESP_OK) {
        APP_LOGE(TAG, "蓝牙配网开启失败: %s", esp_err_to_name(err));
    }
    s_prov_starting = false;
    vTaskDelete(NULL);
}

/*
 * 统一的配网开启入口。
 * hold=true 表示「死锁自动兜底要配网」：此时 WiFi 本来就是连着的，
 * 若沿用旧逻辑「拿到 IP 就关 BLE」，配网会在开启后 200 ms 内被自己关掉。
 */
static void request_prov(const char *reason, bool hold)
{
    if (!reason) reason = "未知";
#ifdef CONFIG_APP_BLE_PROV_ENABLE
    if (ble_prov_active()) {
        /* 已经开着：只刷新保持策略，不重复起协议栈 */
        if (hold) prov_hold_arm();
        return;
    }
    if (s_prov_starting) return;

    if (hold) prov_hold_arm();
    ble_prov_set_reason(reason);
    s_prov_starting = true;
    APP_LOGW(TAG, "请求开启蓝牙配网：%s%s", reason,
             hold ? "（保持模式：WiFi 连上不关）" : "");
    if (xTaskCreate(prov_start_task, "ble_prov", 6144, NULL, 3, NULL) != pdPASS) {
        APP_LOGE(TAG, "蓝牙配网任务创建失败");
        s_prov_starting = false;
    }
#else
    (void)hold;
    APP_LOGW(TAG, "请求开启蓝牙配网（%s），但 CONFIG_APP_BLE_PROV_ENABLE 未启用", reason);
#endif
}

/*
 * 自动兜底开的配网，在「上位机真的连回来了」时提前退出（E-062）。
 *
 * 旧逻辑只认 APP_PROV_HOLD_SEC 超时：上位机在配网期间重启成功，设备已经连上
 * 8888，NimBLE 却还常驻几百秒、LED 一直闪，看起来像「卡在配网出不来」。
 * 保持模式的语义应当是「最长等多久」，而不是「必须等多久」。
 *
 * 三条护栏，避免好心办坏事：
 *  - 只作用于保持模式；WiFi 失败路径开的配网仍由 on_wifi_connected() 回收；
 *  - 连续 2 个主循环节拍（1 s）在线才关，滤掉 TCP 半开 / 瞬连瞬断；
 *  - 等 prov_start_task 收尾（!s_prov_starting），不与 ble_prov_start() 并发。
 */
static void prov_maybe_close_on_link(bool online)
{
    if (!online || !s_prov_hold || s_prov_starting || !ble_prov_active()) {
        s_link_ok_ticks = 0;
        return;
    }
    if (++s_link_ok_ticks < 2) return;

    APP_LOGI(TAG, "上位机已重新连上，自动退出蓝牙配网（无需等待保持超时 %d s）",
             CONFIG_APP_PROV_HOLD_SEC);
    s_prov_hold = false;
    s_prov_hold_until_us = 0;
    s_stop_ble = false;
    s_link_ok_ticks = 0;
    ble_prov_stop();      /* s_running 同步置 false → LED 任务下一拍熄灭 */
}

/* wifi_mgr 的失败回调：这一种在 WiFi 连上后应当自动关闭 */
static void on_need_prov(void)
{
    request_prov("WiFi 连续失败 / 未配置", false);
}

static void on_wifi_connected(void)
{
    if (s_prov_hold) {
        APP_LOGI(TAG, "WiFi 已连上，但配网处于保持模式，不关闭蓝牙");
        return;
    }
    s_stop_ble = true;      /* 由 app_main 安全地回收协议栈 */
}

/* 蓝牙配置写入成功 → 控制通道立即改用新 host/port，无需重启 */
static void on_config_applied(const char *host_ip, uint16_t port)
{
    APP_LOGI(TAG, "配网已写入，控制通道目标热更新为 %s:%u", host_ip, (unsigned)port);
    ctrl_srv_set_target(host_ip, port);
    /* 不在这里关蓝牙：留出时间让上位机读状态确认；保持超时到点自动回收 */
}

/* ------------------------------------------------------------------
 * 配网指示灯
 *
 * 只要蓝牙配网处于开启状态，板载 LED 就按 CONFIG_APP_PROV_LED_BLINK_HZ
 * 闪烁；配网一关立刻熄灭。单独起任务，不占用主循环的 500 ms 节拍
 * （3 Hz 的半周期只有 166 ms，主循环给不出这个粒度）。
 * GPIO / 有效电平 / 频率全部由 menuconfig 菜单 5 配置。
 * ------------------------------------------------------------------ */
#define PROV_LED_GPIO ((gpio_num_t)CONFIG_APP_PROV_LED_GPIO)

static void prov_led_write(bool on)
{
#ifdef CONFIG_APP_PROV_LED_ACTIVE_LOW
    on = !on;
#endif
    gpio_set_level(PROV_LED_GPIO, on ? 1U : 0U);
}

static void prov_led_init(void)
{
    gpio_config_t io = {
        .pin_bit_mask = (1ULL << CONFIG_APP_PROV_LED_GPIO),
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    if (gpio_config(&io) != ESP_OK) {
        APP_LOGE(TAG, "配网指示灯 GPIO%d 配置失败，指示灯不可用",
                 CONFIG_APP_PROV_LED_GPIO);
        return;
    }
    prov_led_write(false);
    APP_LOGI(TAG, "配网指示灯 GPIO%d / %d Hz（仅配网开启期间闪烁）",
             CONFIG_APP_PROV_LED_GPIO, CONFIG_APP_PROV_LED_BLINK_HZ);
}

static void prov_led_task(void *arg)
{
    (void)arg;
    /* 半周期 = 1000/(2*Hz)。Kconfig 把频率限在 1..20，不会除到 0。 */
    const int half_ms = 1000 / (2 * CONFIG_APP_PROV_LED_BLINK_HZ);
    const int step_ms = half_ms > 0 ? half_ms : 1;
    bool was_active = false;
    bool level = false;

    while (true) {
        bool active = ble_prov_active();
        if (!active) {
            if (was_active) {
                prov_led_write(false);  /* 配网关闭：熄灭，不留下常亮 */
                was_active = false;
            }
            level = false;
            vTaskDelay(pdMS_TO_TICKS(100));
            continue;
        }
        if (!was_active) {
            was_active = true;
            level = true;              /* 刚进配网立刻点亮，给肉眼即时反馈 */
        } else {
            level = !level;
        }
        prov_led_write(level);
        vTaskDelay(pdMS_TO_TICKS(step_ms));
    }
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
 * 没有上位机接入时遥测不发，串口收到帧也不打印——
 * 这种"健康但无声"与"任务卡死"在现象上无法区分。心跳把串口计数
 * 打出来，好帧数不再增长就能立刻判断是串口链路停了还是没人连。
 * ------------------------------------------------------------------ */
static void log_heartbeat(void)
{
    app_state_t st;
    app_state_get(&st);
    heater_status_t hs;
    heater_get_status(&hs);

    uint32_t internal = (uint32_t)heap_caps_get_free_size(MALLOC_CAP_INTERNAL);

    /* 设备不换算温度：心跳只打原始值与来源（byte7 / NTC），换算在上位机 */
    char tempbuf[28];
    if (hs.temp_valid) {
        snprintf(tempbuf, sizeof(tempbuf), "%d(%s)", (int)hs.temp_raw,
                 hs.temp_source == HEATER_TEMP_SRC_NTC ? "NTC" : "byte7");
    } else {
        snprintf(tempbuf, sizeof(tempbuf), "--");
    }

    ESP_LOGI(TAG,
             "心跳 %us | WiFi %s %s %ddBm | 上位机 %s | 配网 %s | "
             "串口 好%u 坏%u 温度%s 档位0x%02X 检火0x%02X | 堆 %uK",
             (unsigned)(st.uptime_ms / 1000),
             st.wifi_connected ? (st.ssid[0] ? st.ssid : "已连接") : "未连接",
             st.ip[0] ? st.ip : "-", st.rssi,
             st.host_online ? "在线" : "离线",
             ble_prov_active() ? "开" : "关",
             (unsigned)hs.frames_ok, (unsigned)hs.frames_bad, tempbuf,
             (unsigned)hs.level, (unsigned)hs.flame,
             (unsigned)(internal / 1024));

    /* 串口静默告警：好帧数一直为 0 时，"好0 坏0"既可能是没接模块，
     * 也可能是 TX/RX 接反或波特率不对。主动提示一次，别让人对着 0 猜。 */
    static uint32_t last_ok;
    static uint32_t last_warn_s;
    static bool     warned;
    uint32_t now_s = st.uptime_ms / 1000;

    if (hs.frames_ok != last_ok) {
        last_ok = hs.frames_ok;
        warned = false;                 /* 收到数据后重新武装 */
        last_warn_s = 0;
    } else if (!warned && now_s > 20) {
        warned = true;
        last_warn_s = now_s;
        ESP_LOGW(TAG, "串口 20 秒未收到任何有效帧：检查 TX/RX 是否交叉、模块供电、"
                      "波特率（当前 %u）与校验方式", (unsigned)CONFIG_APP_HEATER_UART_BAUD);
    } else if (warned && now_s - last_warn_s > 60) {
        last_warn_s = now_s;
        ESP_LOGW(TAG, "串口仍无数据（好帧 0，坏帧 %u）", (unsigned)hs.frames_bad);
    }
}

void app_main(void)
{
    bool prev_unfinished = (s_stage_magic == BOOT_STAGE_MAGIC) && (s_stage_last != STAGE_READY);
    uint32_t prev_stage = s_stage_last;
    s_stage_magic = BOOT_STAGE_MAGIC;
    stage_set(STAGE_BOOT);

    /* 配网写入成功后要热更新控制通道目标，先注册回调（只存函数指针） */
    ble_prov_set_applied_cb(on_config_applied);

    ESP_LOGI(TAG, "==== 灶台视觉系统 · 温控节点 fw %d.%d.%d ====",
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

    APP_LOGI(TAG, "控制口 %u / 上位机 %s / 串口 %d(%u 8N1)",
             cfg.ctrl_port, cfg.host_ip, CONFIG_APP_HEATER_UART_PORT,
             (unsigned)cfg.uart_baud);
    APP_LOGI(TAG, "配网策略：上位机连续不可达 %d s 自动开配网（0=关闭）；"
                  "上位机恢复即自动退出（最长保持 %d s）；"
                  "配网期间 LED GPIO%d 以 %d Hz 闪烁",
             CONFIG_APP_PROV_HOST_TIMEOUT_SEC, CONFIG_APP_PROV_HOLD_SEC,
             CONFIG_APP_PROV_LED_GPIO, CONFIG_APP_PROV_LED_BLINK_HZ);

    if (cfg.ctrl_port != CONFIG_APP_CTRL_PORT) {
        APP_LOGW(TAG, "端口来自 NVS（%u），与编译默认值（%u）不同；"
                 "若要以编译值为准请执行 idf.py erase-flash 后重新烧录",
                 cfg.ctrl_port, CONFIG_APP_CTRL_PORT);
    }

    /* 配网指示灯：尽早起，开机就进配网（SSID 为空）时也能立刻看到闪烁 */
    prov_led_init();
    if (xTaskCreate(prov_led_task, "prov_led", 2048, NULL, 2, NULL) != pdPASS) {
        APP_LOGE(TAG, "配网指示灯任务创建失败");
    }

    /* 1) 灶台串口 —— 本节点唯一的外设，也最关键的链路 */
    stage_set(STAGE_HEATER);
    if (heater_init() != ESP_OK) {
        APP_LOGE(TAG, "串口温控初始化失败，仅保留配置通道");
    }

    /* 2) 网络栈 —— 必须早于任何 socket（E-014） */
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
        APP_LOGE(TAG, "网络栈初始化失败，跳过控制通道（否则 socket() 会 panic）");
    }

    /* 3) 控制通道要等拿到 IP 才能连（设备是客户端） */
    stage_set(STAGE_WIFI);
    if (cfg.wifi_ssid[0] == '\0') {
        APP_LOGW(TAG, "未配置 WiFi，直接进入蓝牙配网");
#ifdef CONFIG_APP_BLE_PROV_ENABLE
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
        int64_t now_us = esp_timer_get_time();

        /* 1) WiFi 失败路径开的配网：连上 AP 就回收（保持模式除外） */
        if (s_stop_ble && !s_prov_hold && ble_prov_active()) {
            ble_prov_stop();
        }
        s_stop_ble = false;

        /* 2) 自动兜底触发的配网：APP_PROV_HOLD_SEC 只是「最长保持」，到点回收
         *    NimBLE 内存；上位机提前恢复时由 prov_maybe_close_on_link() 关掉。
         *    若到期仍连不上（例如配网时把新 IP 写错了），重新武装超时，
         *    否则一次写错就永久失去自救入口。 */
        if (s_prov_hold && s_prov_hold_until_us && now_us >= s_prov_hold_until_us) {
            APP_LOGI(TAG, "配网保持 %d s 到期，关闭蓝牙回收内存",
                     CONFIG_APP_PROV_HOLD_SEC);
            s_prov_hold = false;
            s_prov_hold_until_us = 0;
            if (ble_prov_active()) ble_prov_stop();
            s_disconnect_since_us = now_us;
            s_host_timeout_fired = false;
        }

        /* 3) 控制通道启动：重新取配置快照，别用开机时的旧 host
         *    （配网可能发生在拿到 IP 之前） */
        if (!link_started && net_ok) {
            app_state_t st;
            app_state_get(&st);
            if (st.ip[0]) {
                link_started = true;
                app_config_t live;
                app_config_snapshot(&live);
                APP_LOGI(TAG, "本机 IP %s，开始连接上位机 %s:%u",
                         st.ip, live.host_ip, live.ctrl_port);
                stage_set(STAGE_CTRL);
                if (ctrl_srv_start(live.host_ip, live.ctrl_port) != ESP_OK) {
                    APP_LOGE(TAG, "控制通道启动失败（检查上位机 IP 配置 host=%s）",
                             live.host_ip);
                }
            }
        }

        /* 4) 核心：WiFi 没变但上位机换 IP 时，旧逻辑永远不会开配网。
         *    这里对「已启动控制通道却长时间连不上」单独计时，到点主动开配网。
         *    等待时长由 menuconfig 菜单 5 的 APP_PROV_HOST_TIMEOUT_SEC 配置
         *    （默认 30 s）；0 = 关闭。一次失联周期只触发一次，重新连上后重新武装。 */
        if (link_started) {
            bool online = ctrl_srv_connected();
            /* 保持模式提前退出：上位机在配网期间回来了，别让 NimBLE/LED 白占着 */
            prov_maybe_close_on_link(online);
            if (online) {
                s_disconnect_since_us = 0;
                s_host_timeout_fired = false;
            } else {
                if (!s_disconnect_since_us) s_disconnect_since_us = now_us;
                if (!s_host_timeout_fired && CONFIG_APP_PROV_HOST_TIMEOUT_SEC > 0 &&
                    now_us - s_disconnect_since_us >=
                    (int64_t)CONFIG_APP_PROV_HOST_TIMEOUT_SEC * 1000000LL) {
                    s_host_timeout_fired = true;
                    char why[64];
                    snprintf(why, sizeof(why), "上位机连续 %d s 不可达",
                             CONFIG_APP_PROV_HOST_TIMEOUT_SEC);
                    request_prov(why, true);
                }
            }
        }

        if (++hb_tick >= 10) {
            hb_tick = 0;
            log_heartbeat();
        }
    }
}
