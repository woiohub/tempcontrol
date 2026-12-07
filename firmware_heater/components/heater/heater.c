#include "heater.h"
#include "app_state.h"

#include <stdio.h>
#include <string.h>
#include <math.h>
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

/* 新增的 Kconfig 项在**旧的** build/config/sdkconfig.h 里可能还没生成：
 * 预处理 `#if` 中未定义的宏会被当成 0，于是整个确认/补发闭环会被
 * **静默关闭**——编译不报错、烧录后却退回「只写一次串口」的旧行为（E-067）。
 * 这里给三项兜底默认值；只要重新跑过 menuconfig / idf.py reconfigure，
 * sdkconfig.h 里就有显式定义，一律以用户配置为准（包括 0 = 主动关闭）。
 * 兜底值必须与 main/Kconfig.projbuild 的 default 保持一致。 */
#ifndef CONFIG_APP_HEATER_LEVEL_ACK_WINDOW_MS
#define CONFIG_APP_HEATER_LEVEL_ACK_WINDOW_MS 900
#endif
#ifndef CONFIG_APP_HEATER_LEVEL_ACK_GAP_MS
#define CONFIG_APP_HEATER_LEVEL_ACK_GAP_MS   200
#endif
#ifndef CONFIG_APP_HEATER_LEVEL_ACK_RETRIES
#define CONFIG_APP_HEATER_LEVEL_ACK_RETRIES  2
#endif

/* send_frame() 的定义在文件后半的「发送」段，但 handle_frame() 的补发路径
 * 要提前调用它。C 不允许「先调用、后定义」：隐式声明会被
 * -Werror=implicit-function-declaration 拦下，并和后面的 static 定义冲突（E-067）。 */
static esp_err_t send_frame(const uint8_t *frame, size_t len);

/* ---------------- 档位下发确认与有界补发（E-066） ----------------
 * 现场 CH340 单帧、间隔 5 s 时三档 100% 生效；改由上位机 UI 连点后偶发丢帧。
 * 模块采纳一条 0xCC 帧需要约 250~300 ms（2~3 个 120 ms 上报周期），
 * 落在这个窗口内的下一帧会被丢掉。旧实现 `uart_write_bytes()` 一写完就
 * 回 ACK=OK，既不检查模块有没有采纳，也不补发；上位机 ACK 重试又复用同一
 * seq，被 ctrl_srv 的 dedup_hit() 判重吞掉 —— 丢了就永远丢了。
 *
 * 这里补一层**链路级**闭环（不是策略）：下发后记下目标档位与整帧副本，
 * 由 RX 任务在每帧模块上报时检查 byte2；没变成目标档位就按固定间隔
 * 有界补发，变了就清账，超时就停手并留一条 WARN 日志。
 * 设备仍然**不选择档位、不持久化档位、断链不动作**，只是保证上位机
 * 指定的那一帧真的被模块采纳；用户连点时后一条命令覆盖前一条 pending，
 * 只保证最后一档，避免把中间档位又补发回来。
 *
 * 窗口/间隔/次数都在 menuconfig 菜单 2 可配，窗口设 0 即完全关闭本功能。
 */
#define LEVEL_ACK_ON  (CONFIG_APP_HEATER_LEVEL_ACK_WINDOW_MS > 0 && \
                       CONFIG_APP_HEATER_LEVEL_ACK_RETRIES > 0)

typedef struct {
    uint8_t  target;            /* 期望模块回显的档位；0 = 无待确认下发 */
    uint8_t  frame[10];         /* 待补发的整帧副本（含正确校验和） */
    uint8_t  retries;           /* 已补发次数 */
    int64_t  deadline_us;       /* 确认截止时刻 */
    int64_t  next_retry_us;     /* 下次允许补发的时刻 */
} level_pending_t;

/* 只由 heater_set_level()（ctrl 任务）与 handle_frame()（RX 任务）访问，
 * 统一在 s_st_lock 保护下读写。绝不在持锁期间调 send_frame()（后者要 s_tx_lock）。 */
static level_pending_t   s_level_pending;

/* ---------------- 温度处理（E-065） ----------------
 * 模块温度字段只有 1 字节：0~255℃。实测越过 255 后，上报值回绕成
 * 「真实温度 - 255」（250 → 253 → 255 → 0 → 1 …，对应真实 255 → 256 → 257 …）。
 * 旧架构把这个字节原样上抛，让上位机做饱和/还原，显示永远停在 255℃。
 * 现在**设备侧**累计回绕轮数并补偿成真实摄氏度，只上报一个 temp_c；
 * 上位机不再持有任何换算、回绕识别、饱和保持或 temp_raw（E-065）。
 *
 * 判据沿用原上位机逻辑但改成双向：上一帧 ≥240 且本帧 ≤30 = 升温越过 255；
 * 已补偿时上一帧 ≤30 且本帧 ≥240 = 降温回落到 255 以内。帧本身带累加校验，
 * 校验不过的字节不会进这里，所以不需要额外防抖。
 */
#define TEMP_WRAP_PREV_RAW  240u        /* 判回绕的高位/低位阈值 */
#define TEMP_WRAP_CUR_RAW   30u
#define TEMP_WRAP_GAP_US    5000000LL   /* 5 s 无帧：视为灶台关火冷却，补偿归零 */

/* 20 字节兼容帧的 NTC ADC → 摄氏度（Beta 公式）。
 * 本模块实测不发这种帧（E-036），保留仅作换模块兜底；换算同样放在设备侧，
 * 保证上位机在任何布局下都只收到 temp_c。 */
#define NTC_R25             10000.0f
#define NTC_BETA            3950.0f
#define NTC_SERIES          10000.0f
#define NTC_ADC_FULL        4095.0f     /* 12 位 ADC */

static int16_t s_temp_wraps;            /* 累计回绕轮数（降温回落时递减） */
static uint8_t s_temp_prev_raw;
static bool    s_temp_has_prev;
static int64_t s_temp_last_us;

static int16_t compensate_temp(uint8_t raw)
{
    int64_t now = esp_timer_get_time();
    if (s_temp_has_prev && now - s_temp_last_us > TEMP_WRAP_GAP_US) {
        /* 长时间无帧（模块掉电 / 灶台熄火冷却）：重新以 0 为基准 */
        s_temp_wraps = 0;
        s_temp_has_prev = false;
    }
    s_temp_last_us = now;

    int16_t before = s_temp_wraps;
    if (s_temp_has_prev) {
        if (s_temp_prev_raw >= TEMP_WRAP_PREV_RAW && raw <= TEMP_WRAP_CUR_RAW) {
            s_temp_wraps++;                       /* 升温越过 255 */
        } else if (s_temp_wraps > 0 &&
                   s_temp_prev_raw <= TEMP_WRAP_CUR_RAW && raw >= TEMP_WRAP_PREV_RAW) {
            s_temp_wraps--;                       /* 降温回落到 255 以内 */
        }
    }
    s_temp_prev_raw = raw;
    s_temp_has_prev = true;

    int32_t c = (int32_t)raw + (int32_t)s_temp_wraps *
                (int32_t)CONFIG_APP_HEATER_TEMP_WRAP_STEP;
    if (c > INT16_MAX) c = INT16_MAX;
    if (c < INT16_MIN) c = INT16_MIN;
    if (s_temp_wraps != before) {
        APP_LOGI(TAG, "温度回绕补偿：第 %d 轮，原始 0x%02X → %d℃（步长 %d）",
                 (int)s_temp_wraps, raw, (int)c,
                 (int)CONFIG_APP_HEATER_TEMP_WRAP_STEP);
    }
    return (int16_t)c;
}

static int16_t ntc_adc_to_c(uint16_t adc)
{
    float x = (float)adc;
    if (x < 1.0f) x = 1.0f;
    if (x > NTC_ADC_FULL - 1.0f) x = NTC_ADC_FULL - 1.0f;
    float r = NTC_SERIES * x / (NTC_ADC_FULL - x);
    float inv_t = 1.0f / 298.15f + logf(r / NTC_R25) / NTC_BETA;
    return (int16_t)(1.0f / inv_t - 273.15f);
}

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
 * 帧处理只做两件事：拆帧、把模块温度变成**补偿后的真实摄氏度**。
 * 档位语义、检火推断、超温降档仍全部在上位机（host/app/core/device_state.py、
 * safety.py）；设备只上抛 temp_c 这一个温度字段（E-065 / E-038）。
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
        /* 兼容布局：byte17/18 是 NTC 原始 ADC 值，换算在设备侧完成。 */
        st.temp_c = ntc_adc_to_c((uint16_t)(((uint16_t)f[17] << 8) | f[18]));
    } else {
        /* 实测布局：BB 09 <档位> 00 00 00 00 <温度> <cksum>
         * byte7 是模块给的 1 字节摄氏度；先做 255 回绕补偿再上抛。 */
        st.temp_c = compensate_temp(f[CONFIG_APP_HEATER_SHORT_TEMP_BYTE]);
    }
    st.temp_valid = true;

    /* 下发确认：模块把 byte2 改成目标档位 = 采纳了这一帧。
     * 判定与状态更新同在 s_st_lock 内完成；补发动作必须**出锁之后**再做，
     * 因为 send_frame() 要拿 s_tx_lock，两把锁嵌套会在并发下发时死锁。 */
    uint8_t resend[10] = {0};
    bool    do_resend = false;
#if LEVEL_ACK_ON
    /* 时间戳只在闭环启用时用得上；窗口关闭时若还留着，-Wall 会报
     * unused-variable（E-067），也没必要白跑一次 esp_timer_get_time()。 */
    const int64_t now_us = esp_timer_get_time();
#endif

    xSemaphoreTake(s_st_lock, portMAX_DELAY);
    s_status = st;
#if LEVEL_ACK_ON
    if (s_level_pending.target != 0) {
        if (st.level == s_level_pending.target) {
            APP_LOGI(TAG, "档位 0x%02X 已被模块采纳（byte2 回显确认，补发 %u 次）",
                     s_level_pending.target, (unsigned)s_level_pending.retries);
            s_level_pending.target = 0;
        } else if (now_us >= s_level_pending.deadline_us) {
            APP_LOGW(TAG, "档位 0x%02X 在 %d ms 内未被采纳（回显仍 0x%02X，已补发 %u 次），停止补发",
                     s_level_pending.target, CONFIG_APP_HEATER_LEVEL_ACK_WINDOW_MS,
                     st.level, (unsigned)s_level_pending.retries);
            s_level_pending.target = 0;
        } else if (now_us >= s_level_pending.next_retry_us &&
                   s_level_pending.retries < CONFIG_APP_HEATER_LEVEL_ACK_RETRIES) {
            memcpy(resend, s_level_pending.frame, sizeof(resend));
            s_level_pending.retries++;
            s_level_pending.next_retry_us = now_us +
                (int64_t)CONFIG_APP_HEATER_LEVEL_ACK_GAP_MS * 1000LL;
            do_resend = true;
        }
    }
#endif
    xSemaphoreGive(s_st_lock);

    if (do_resend) {
        char hex[sizeof(resend) * 3 + 1];
        int pos = 0;
        for (size_t i = 0; i < sizeof(resend) && pos <= (int)sizeof(hex) - 4; i++) {
            pos += snprintf(hex + pos, sizeof(hex) - (size_t)pos, "%02X ", resend[i]);
        }
        hex[pos] = '\0';
        APP_LOGW(TAG, "回显未确认，补发 #%u %s",
                 (unsigned)s_cfg_frames, hex);
        send_frame(resend, sizeof(resend));
    }

    app_state_set_level(st.level);
    app_state_set_flame(st.flame);
    app_state_set_temp(st.temp_c, st.temp_valid);

    static bool announced;
    if (!announced) {
        announced = true;
        APP_LOGI(TAG, "首帧解析成功 len=%u level=0x%02X 检火字节=0x%02X 温度=%d℃ 补偿轮数=%d",
                 (unsigned)len, st.level, f[6], (int)st.temp_c, (int)s_temp_wraps);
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

/* 构帧与打日志分开：调火帧要在确认闭环里留一份整帧副本用于补发（E-066），
 * 关火帧走 build_and_send() 老路径，两者共用同一份构帧/校验代码。 */
static void make_frame(uint8_t f[10], uint8_t level, bool left_off, bool right_off)
{
    memset(f, 0, 10);
    f[0] = 0xCC;
    f[1] = 0x0A;
    f[2] = level;
    f[3] = left_off  ? 0xAA : 0x00;
    f[4] = right_off ? 0xAA : 0x00;
    f[9] = calc_checksum(f, 10);
}

static void log_downlink(const uint8_t *f, size_t len, uint8_t level,
                         bool left_off, bool right_off)
{
    s_cfg_frames++;

    const char *what = (left_off && right_off) ? "左右都关火"
                     : left_off                ? "关左灶"
                     : right_off               ? "关右灶"
                                               : heater_level_name(level);

    /* 打印**完整 10 字节**，不只是几个字段：
     * 现场排查"点了没反应"时，唯一能拿到的事实就是"到底往串口写了什么"。
     * 有了整帧 hex，用户可以直接拿它跟模块手册的示例帧逐字节比对（E-046）。 */
    char hex[10 * 3 + 1];
    int pos = 0;
    /* 每字节占 3 字符（"XX "），最后 1 字节留给 '\0'：
     * 所以循环条件是 pos <= sizeof(hex) - 4，而不是 < —— 写成 < 会漏掉最后一字节，
     * 日志里正好缺校验和，等于把最有用的那一位丢了。 */
    for (size_t i = 0; i < len && i < 10 && pos <= (int)sizeof(hex) - 4; i++) {
        pos += snprintf(hex + pos, sizeof(hex) - (size_t)pos, "%02X ", f[i]);
    }
    hex[pos] = '\0';
    APP_LOGI(TAG, "TX #%u %s(%s) %u 字节",
             (unsigned)s_cfg_frames, hex, what, (unsigned)len);
}

static esp_err_t build_and_send(uint8_t level, bool left_off, bool right_off)
{
    uint8_t f[10];
    make_frame(f, level, left_off, right_off);
    log_downlink(f, sizeof(f), level, left_off, right_off);
    return send_frame(f, sizeof(f));
}

#if LEVEL_ACK_ON
/* 登记一条待确认的调火下发。若模块回显本来就等于目标档位，回显无法区分
 * "采纳了"与"根本没动"，此时不设 pending（帧本身已下发，幂等无害）。 */
static void arm_level_confirm(const uint8_t f[10], uint8_t level)
{
    xSemaphoreTake(s_st_lock, portMAX_DELAY);
    if (s_status.level == level) {
        s_level_pending.target = 0;
        APP_LOGI(TAG, "档位 0x%02X 与模块回显相同，跳过回显确认（帧已下发）", level);
    } else {
        s_level_pending.target = level;
        memcpy(s_level_pending.frame, f, 10);
        s_level_pending.retries = 0;
        const int64_t now = esp_timer_get_time();
        s_level_pending.deadline_us = now +
            (int64_t)CONFIG_APP_HEATER_LEVEL_ACK_WINDOW_MS * 1000LL;
        s_level_pending.next_retry_us = now +
            (int64_t)CONFIG_APP_HEATER_LEVEL_ACK_GAP_MS * 1000LL;
    }
    xSemaphoreGive(s_st_lock);
}
#endif

esp_err_t heater_set_level(uint8_t level)
{
    if (!heater_level_valid(level)) {
        return ESP_ERR_INVALID_ARG;
    }

    uint8_t f[10];
    make_frame(f, level, false, false);
    log_downlink(f, sizeof(f), level, false, false);
    esp_err_t err = send_frame(f, sizeof(f));
    if (err != ESP_OK) {
        return err;
    }
#if LEVEL_ACK_ON
    arm_level_confirm(f, level);
#endif
    return ESP_OK;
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
    memset(&s_level_pending, 0, sizeof(s_level_pending));  /* 热重启不留待确认下发（E-066） */
    s_status.flame = 0xFF;      /* 未收到帧前的占位值：模块正常不会发 0xFF，上位机可据此判"无数据" */
    s_status.level = 0x00;
    /* 补偿状态随串口初始化一起复位，避免热重启后残留上一轮回绕计数 */
    s_temp_wraps = 0;
    s_temp_prev_raw = 0;
    s_temp_has_prev = false;
    s_temp_last_us = 0;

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
    /* 开机自证：闭环是「静默失效」最容易中招的功能——sdkconfig.h 没重新生成时
     * 三个宏缺失会被 #if 当成 0。把实际生效的参数打出来，monitor 一眼可查（E-067）。 */
#if LEVEL_ACK_ON
    APP_LOGI(TAG, "档位回显确认已启用 窗口=%dms 补发间隔=%dms 最多补发=%d次",
             (int)CONFIG_APP_HEATER_LEVEL_ACK_WINDOW_MS,
             (int)CONFIG_APP_HEATER_LEVEL_ACK_GAP_MS,
             (int)CONFIG_APP_HEATER_LEVEL_ACK_RETRIES);
#else
    APP_LOGW(TAG, "档位回显确认已关闭（menuconfig 菜单 2：窗口=0 或重试=0，或 sdkconfig.h 未重新生成）");
#endif
    return ESP_OK;
}
