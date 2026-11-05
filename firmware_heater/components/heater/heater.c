#include "heater.h"
#include "app_state.h"

#include <stdio.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "driver/uart.h"
#include "esp_check.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "sdkconfig.h"

static const char *TAG = "heater";

#define RX_BUF_SIZE     1024
#define TX_TIMEOUT_MS   200
#define RX_POLL_MS      50
#define ACC_CAP         64

static uart_port_t       s_port = (uart_port_t)CONFIG_APP_HEATER_UART_PORT;
static SemaphoreHandle_t s_tx_lock;
static SemaphoreHandle_t s_st_lock;
static heater_status_t   s_status;
static uint32_t          s_cfg_frames;      /* 配置帧序号，便于日志 */
static volatile bool     s_sniff;

/* ---------------- 校验 ---------------- */
static uint8_t calc_checksum(const uint8_t *p, size_t len_including_checksum)
{
#if CONFIG_APP_HEATER_CKSUM_SKIP_HEADER
    const uint8_t *start = p + 1;
#else
    const uint8_t *start = p;
#endif
    const uint8_t *end = p + len_including_checksum - 1;   /* 不含校验字节 */
    uint32_t sum = 0;
    for (const uint8_t *q = start; q < end; q++) {
        sum += *q;
    }
    return (uint8_t)(sum & 0xFF);
}

static bool checksum_ok(const uint8_t *frame, size_t len)
{
    return calc_checksum(frame, len) == frame[len - 1];
}

/* ---------------- 解析 ----------------
 * **纯转发**：只拆帧、只做字段搬运，一个换算都不做。
 * 温度换算、档位语义、检火推断、量程回绕、超温降档全部在上位机
 * （host/app/core/device_state.py、safety.py）。
 * 设备只告诉上位机「原始值是多少」和「这个原始值是从哪种帧来的」（TAG_TEMP_SRC）。
 */
static void handle_frame(const uint8_t *f, size_t len)
{
    heater_status_t st;
    xSemaphoreTake(s_st_lock, portMAX_DELAY);
    st = s_status;
    xSemaphoreGive(s_st_lock);

    st.frame_seen = true;
    st.frames_ok++;
    st.level = f[2];      /* byte2 原值。实测手动切中火/小火时它仍是 0x0E，
                           * 可能只是"上位机最后下发的目标档位"，语义交给上位机 */
    st.flame = f[6];      /* byte6 原值。实测恒为 0x00（模块没有检火位），
                           * 同样不做映射，由上位机结合温度推断 */

    if (len >= 20) {
        /* 兼容布局：byte17/18 是 NTC 原始 ADC 值。**原样上抛**，
         * 换算是上位机的事（Beta 公式需要 R25/B/分压电阻，那是解释规则不是搬运）。 */
        st.temp_raw    = (int16_t)(((uint16_t)f[17] << 8) | f[18]);
        st.temp_source = HEATER_TEMP_SRC_NTC;
        st.temp_valid  = true;
    } else {
        /* 实测布局：BB 09 <档位> 00 00 00 00 <温度> <cksum>
         * byte7 是模块直接给的摄氏度数值，同样只搬原值、不换算不钳位。 */
        st.temp_raw    = (int16_t)f[CONFIG_APP_HEATER_SHORT_TEMP_BYTE];
        st.temp_source = HEATER_TEMP_SRC_BYTE;
        st.temp_valid  = true;
    }

    xSemaphoreTake(s_st_lock, portMAX_DELAY);
    s_status = st;
    xSemaphoreGive(s_st_lock);

    app_state_set_level(st.level);
    app_state_set_flame(st.flame);
    app_state_set_temp(st.temp_raw, st.temp_source, st.temp_valid);

    static bool announced;
    if (!announced) {
        announced = true;
        APP_LOGI(TAG, "首帧解析成功 len=%u level=0x%02X 检火字节=0x%02X 温度原值=%d 来源=%s",
                 (unsigned)len, st.level, f[6], (int)st.temp_raw,
                 st.temp_source == HEATER_TEMP_SRC_NTC ? "NTC_ADC" : "模块直给");
    }
}

static void parse_byte(uint8_t b)
{
    static uint8_t  buf[ACC_CAP];
    static size_t   n;
    static int64_t  last_warn_us;

    if (n == 0 && b != 0xBB) {
        return;                       /* 找帧头 */
    }
    if (n < ACC_CAP) {
        buf[n++] = b;
    }
    if (n < 2) {
        return;                       /* 还看不到帧长字节 */
    }

    /*
     * byte1 是帧长：0x09 = 9 字节短帧，0x14 = 20 字节扩展帧（含 NTC）。
     * 旧实现写死 `buf[1] != 0x09 → 滑动重同步`，于是 0x14 的扩展帧在第一步就被
     * 当成噪声静默丢掉：既不进 frames_ok 也不进 frames_bad，设备端表现为
     * 「串口 好 0 坏 0」，看起来像"模块没接上"，实际是帧被吃掉了（E-022）。
     */
#if CONFIG_APP_HEATER_RX_LAYOUT_SHORT
    const size_t frame_len = (buf[1] == 0x09) ? 9u : 0u;
#elif CONFIG_APP_HEATER_RX_LAYOUT_EXT
    const size_t frame_len = (buf[1] == 0x14) ? 20u : 0u;
#else
    const size_t frame_len = (buf[1] == 0x14) ? 20u
                           : ((buf[1] == 0x09) ? 9u : 0u);
#endif

    if (frame_len == 0) {
        /* 未知帧长：限频告警，别再静默 —— 这条日志就是"好0坏0"的答案 */
        int64_t now = esp_timer_get_time();
        if (now - last_warn_us > 5000000LL) {
            last_warn_us = now;
            APP_LOGW(TAG, "收到 BB %02X：帧长字节既非 0x09 也非 0x14，已跳过（核对模块协议）",
                     buf[1]);
        }
        memmove(buf, buf + 1, --n);
        return;
    }

    if (n < frame_len) {
        return;                       /* 还没收全 */
    }

    if (checksum_ok(buf, frame_len)) {
        handle_frame(buf, frame_len);
        n = 0;
        return;
    }

#if !defined(CONFIG_APP_HEATER_RX_LAYOUT_SHORT)
    /* 也存在「byte1 恒为 0x09、实际却是 20 字节」的模块变体（文档 6.4 T1）。
     * 短帧校验不过时，AUTO/EXT 模式再按 20 字节试一次。 */
    if (frame_len == 9 && n >= 20 && checksum_ok(buf, 20)) {
        handle_frame(buf, 20);
        n = 0;
        return;
    }
#endif

    xSemaphoreTake(s_st_lock, portMAX_DELAY);
    s_status.frames_bad++;
    xSemaphoreGive(s_st_lock);
    app_state_inc_uart_err();
    APP_LOGD(TAG, "校验失败，重同步 len=%u byte1=0x%02X", (unsigned)n, buf[1]);
    memmove(buf, buf + 1, --n);

    if (n >= ACC_CAP) {
        n = 0;                        /* 防御：极端畸形流复位 */
    }
}

/* ---------------- 发送 ---------------- */
static esp_err_t send_frame(const uint8_t *frame, size_t len)
{
    xSemaphoreTake(s_tx_lock, portMAX_DELAY);
    int written = uart_write_bytes(s_port, (const char *)frame, len);
    esp_err_t err = (written == (int)len) ? ESP_OK : ESP_FAIL;
    if (err == ESP_OK) {
        err = uart_wait_tx_done(s_port, pdMS_TO_TICKS(TX_TIMEOUT_MS));
    }
    xSemaphoreGive(s_tx_lock);
    if (err != ESP_OK) {
        app_state_inc_uart_err();
        APP_LOGE(TAG, "串口发送失败: %s", esp_err_to_name(err));
    }
    return err;
}

/* ---------------- 档位编码 ----------------
 * 档位是协议字段，不是配置项：放在 heater 层，app_config 只存链路/串口参数。
 * 这里只做"取值是否合法"和"打日志用的人话"，不决定该用哪一档。
 */
bool heater_level_valid(uint8_t level)
{
    return level == HEATER_LEVEL_LOW || level == HEATER_LEVEL_MID || level == HEATER_LEVEL_HIGH;
}

const char *heater_level_name(uint8_t level)
{
    switch (level) {
    case HEATER_LEVEL_LOW:  return "小火";
    case HEATER_LEVEL_MID:  return "中火";
    case HEATER_LEVEL_HIGH: return "大火";
    case 0x00:              return "关火";
    default:                return "未知档位";
    }
}

static esp_err_t build_and_send(uint8_t level, bool left_off, bool right_off)
{
    uint8_t f[10];
    memset(f, 0, sizeof(f));
    f[0] = 0xCC;
    f[1] = 0x0A;
    f[2] = level;
    f[3] = left_off  ? 0xAA : 0x00;
    f[4] = right_off ? 0xAA : 0x00;
    f[9] = calc_checksum(f, sizeof(f));
    s_cfg_frames++;

    const char *what = (left_off && right_off) ? "左右都关火"
                     : left_off                ? "关左灶"
                     : right_off               ? "关右灶"
                                               : heater_level_name(level);

    /* 打印**完整 10 字节**，不只是几个字段：
     * 现场排查"点了没反应"时，唯一能拿到的事实就是"到底往串口写了什么"。
     * 有了整帧 hex，用户可以直接拿它跟模块手册的示例帧逐字节比对（E-046）。 */
    char hex[sizeof(f) * 3 + 1];
    int pos = 0;
    /* 每字节占 3 字符（"XX "），最后 1 字节留给 '\0'：
     * 所以循环条件是 pos <= sizeof(hex) - 4，而不是 < —— 写成 < 会漏掉最后一字节，
     * 日志里正好缺校验和，等于把最有用的那一位丢了。 */
    for (size_t i = 0; i < sizeof(f) && pos <= (int)sizeof(hex) - 4; i++) {
        pos += snprintf(hex + pos, sizeof(hex) - (size_t)pos, "%02X ", f[i]);
    }
    hex[pos] = '\0';
    APP_LOGI(TAG, "TX #%u %s(%s) %u 字节",
             (unsigned)s_cfg_frames, hex, what, (unsigned)sizeof(f));
    return send_frame(f, sizeof(f));
}

esp_err_t heater_set_level(uint8_t level)
{
    if (!heater_level_valid(level)) {
        return ESP_ERR_INVALID_ARG;
    }
    return build_and_send(level, false, false);
}

esp_err_t heater_flame_off(uint8_t side, uint8_t level)
{
    bool left  = (side & HEATER_SIDE_LEFT)  != 0;
    bool right = (side & HEATER_SIDE_RIGHT) != 0;

    /* 灶位缺省（0 或越界）按"双灶都关"处理：这是接口缺省语义，
     * 不代表设备替用户做安全决策 —— 关火本身已经是上位机的决策。 */
    if (!left && !right) {
        left = right = true;
    }
    /* 档位由上位机带下来原样写进 byte2，设备不自己挑档位（E-038） */
    return build_and_send(level, left, right);
}

void heater_set_sniff(bool on)
{
    s_sniff = on;
    APP_LOGW(TAG, "串口抓包 %s", on ? "开启" : "关闭");
}

uint32_t heater_err_count(void)
{
    uint32_t v;
    xSemaphoreTake(s_st_lock, portMAX_DELAY);
    v = s_status.frames_bad;
    xSemaphoreGive(s_st_lock);
    return v;
}

void heater_get_status(heater_status_t *out)
{
    if (!out) return;
    xSemaphoreTake(s_st_lock, portMAX_DELAY);
    *out = s_status;
    xSemaphoreGive(s_st_lock);
}

/* ---------------- 接收任务 ---------------- */
static void heater_rx_task(void *arg)
{
    uint8_t chunk[CONFIG_APP_UART_SNIFF_MAX];
    char hex[CONFIG_APP_UART_SNIFF_MAX * 3 + 8];

    while (true) {
        int n = uart_read_bytes(s_port, chunk, sizeof(chunk), pdMS_TO_TICKS(RX_POLL_MS));
        if (n <= 0) {
            continue;
        }
        if (s_sniff) {
            int pos = 0;
            for (int i = 0; i < n && pos < (int)sizeof(hex) - 4; i++) {
                pos += snprintf(hex + pos, sizeof(hex) - pos, "%02X ", chunk[i]);
            }
            hex[pos] = '\0';
            APP_LOGI(TAG, "RX[%d]: %s", n, hex);
        }
        for (int i = 0; i < n; i++) {
            parse_byte(chunk[i]);
        }
    }
}

/* ---------------- 引脚占用检查 ----------------
 * ESP32-S3 上这些引脚下场很惨，配成 UART 会造成"日志突然没了"甚至起不来：
 *   43/44  UART0 控制台（U0TXD/U0RXD）——被 UART1 抢走后，所有日志与 panic 文本全部消失
 *   19/20  USB D-/D+
 *   26-32  SPI Flash
 *   33-37  Octal PSRAM（本工程 CONFIG_SPIRAM_MODE_OCT=y）
 * 返回非 NULL 即为不可用，并给出原因。
 */
static const char *pin_reserved(int pin)
{
    if (pin == 43 || pin == 44) return "UART0 控制台引脚";
    if (pin == 19 || pin == 20) return "USB D-/D+";
    if (pin >= 26 && pin <= 32) return "SPI Flash";
    if (pin >= 33 && pin <= 37) return "Octal PSRAM";
    return NULL;
}

esp_err_t heater_init(void)
{
    const char *tx_why = pin_reserved(CONFIG_APP_HEATER_UART_TX_GPIO);
    const char *rx_why = pin_reserved(CONFIG_APP_HEATER_UART_RX_GPIO);
    if (tx_why || rx_why) {
        /* 关键：绝不能在报错前动引脚。否则控制台被抢，连这条错误都看不到。 */
        ESP_LOGE(TAG, "串口引脚冲突：TX=%d(%s) RX=%d(%s)，已跳过串口初始化。"
                      "请在 menuconfig 里改用空闲引脚（建议 TX=47 / RX=48）。",
                 CONFIG_APP_HEATER_UART_TX_GPIO, tx_why ? tx_why : "可用",
                 CONFIG_APP_HEATER_UART_RX_GPIO, rx_why ? rx_why : "可用");
        return ESP_ERR_INVALID_STATE;
    }

    s_tx_lock = xSemaphoreCreateMutex();
    s_st_lock = xSemaphoreCreateMutex();
    if (!s_tx_lock || !s_st_lock) return ESP_ERR_NO_MEM;
    memset(&s_status, 0, sizeof(s_status));
    s_status.flame = 0xFF;      /* 未收到帧前的占位值：模块正常不会发 0xFF，上位机可据此判"无数据" */
    s_status.level = 0x00;

    const uart_config_t cfg = {
        .baud_rate  = CONFIG_APP_HEATER_UART_BAUD,
        .data_bits  = UART_DATA_8_BITS,
        .parity     = UART_PARITY_DISABLE,
        .stop_bits  = UART_STOP_BITS_1,
        .flow_ctrl  = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    ESP_RETURN_ON_ERROR(uart_driver_install(s_port, RX_BUF_SIZE, 0, 0, NULL, 0), TAG, "uart install");
    ESP_RETURN_ON_ERROR(uart_param_config(s_port, &cfg), TAG, "uart param");
    ESP_RETURN_ON_ERROR(uart_set_pin(s_port,
                                     CONFIG_APP_HEATER_UART_TX_GPIO,
                                     CONFIG_APP_HEATER_UART_RX_GPIO,
                                     UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE), TAG, "uart pin");
    ESP_RETURN_ON_ERROR(uart_set_rx_timeout(s_port, 2), TAG, "uart rx timeout");

    BaseType_t ok = xTaskCreatePinnedToCore(heater_rx_task, "heater_rx", 4096, NULL, 6, NULL, 0);
    if (ok != pdPASS) return ESP_ERR_NO_MEM;

    APP_LOGI(TAG, "初始化完成 port=%d baud=%d tx=%d rx=%d",
             (int)s_port, CONFIG_APP_HEATER_UART_BAUD,
             CONFIG_APP_HEATER_UART_TX_GPIO, CONFIG_APP_HEATER_UART_RX_GPIO);
    return ESP_OK;
}
