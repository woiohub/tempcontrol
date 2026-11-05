#include "camera_hal.h"
#include "app_config.h"
#include "app_state.h"

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_check.h"
#include "sdkconfig.h"

static const char *TAG = "camera";
static camera_info_t s_info;
static uint8_t       s_quality;
static bool          s_ready;      /* 只有初始化真正成功才置位 */

#if defined(CONFIG_APP_CAM_FRAMESIZE_QQVGA)
#define CAM_FRAME_SIZE FRAMESIZE_QQVGA
#elif defined(CONFIG_APP_CAM_FRAMESIZE_CIF)
#define CAM_FRAME_SIZE FRAMESIZE_CIF
#elif defined(CONFIG_APP_CAM_FRAMESIZE_VGA)
#define CAM_FRAME_SIZE FRAMESIZE_VGA
#else
#define CAM_FRAME_SIZE FRAMESIZE_QVGA
#endif

static framesize_t frame_size_from_cfg(void)
{
    return CAM_FRAME_SIZE;
}

static void frame_size_to_wh(framesize_t fs, uint16_t *w, uint16_t *h)
{
    switch (fs) {
    case FRAMESIZE_QQVGA: *w = 160; *h = 120; break;
    case FRAMESIZE_QVGA:  *w = 320; *h = 240; break;
    case FRAMESIZE_CIF:   *w = 400; *h = 296; break;
    case FRAMESIZE_VGA:   *w = 640; *h = 480; break;
    default:              *w = 320; *h = 240; break;
    }
}

esp_err_t camera_hal_init(void)
{
    app_config_t cfg;
    app_config_snapshot(&cfg);
    s_quality = cfg.jpeg_quality;

    framesize_t fs = frame_size_from_cfg();
#if defined(CONFIG_APP_CAM_SENSOR_SC030IOT)
    const pixformat_t pixfmt = PIXFORMAT_YUV422;   /* SC030IOT 仅支持 YUV422 */
#else
    const pixformat_t pixfmt = PIXFORMAT_JPEG;
#endif

    camera_config_t c = {
        .pin_pwdn     = CONFIG_APP_CAM_PIN_PWDN,
        .pin_reset    = CONFIG_APP_CAM_PIN_RESET,
        .pin_xclk     = CONFIG_APP_CAM_PIN_XCLK,
        .pin_sccb_sda = CONFIG_APP_CAM_PIN_SIOD,
        .pin_sccb_scl = CONFIG_APP_CAM_PIN_SIOC,
        .pin_d7       = CONFIG_APP_CAM_PIN_D7,
        .pin_d6       = CONFIG_APP_CAM_PIN_D6,
        .pin_d5       = CONFIG_APP_CAM_PIN_D5,
        .pin_d4       = CONFIG_APP_CAM_PIN_D4,
        .pin_d3       = CONFIG_APP_CAM_PIN_D3,
        .pin_d2       = CONFIG_APP_CAM_PIN_D2,
        .pin_d1       = CONFIG_APP_CAM_PIN_D1,
        .pin_d0       = CONFIG_APP_CAM_PIN_D0,
        .pin_vsync    = CONFIG_APP_CAM_PIN_VSYNC,
        .pin_href     = CONFIG_APP_CAM_PIN_HREF,
        .pin_pclk     = CONFIG_APP_CAM_PIN_PCLK,

        .xclk_freq_hz = CONFIG_APP_CAM_XCLK_HZ,
        .ledc_timer   = LEDC_TIMER_0,
        .ledc_channel = LEDC_CHANNEL_0,

        .pixel_format = pixfmt,
        .frame_size   = fs,
        .jpeg_quality = s_quality,
        .fb_count     = 2,
        .fb_location  = CAMERA_FB_IN_PSRAM,
        .grab_mode    = CAMERA_GRAB_LATEST,
    };

    s_ready = false;
    esp_err_t err = esp_camera_init(&c);
    if (err != ESP_OK) {
        APP_LOGE(TAG, "摄像头初始化失败 0x%x（请检查 Kconfig 引脚）", err);
        return err;
    }

    sensor_t *s = esp_camera_sensor_get();
    if (s) {
        /* bool 型 Kconfig 未被选中时不会生成宏，这里显式归零，
         * 避免直接当值使用时报 undeclared。 */
#ifdef CONFIG_APP_CAM_VFLIP
        const int vflip = 1;
#else
        const int vflip = 0;
#endif
#ifdef CONFIG_APP_CAM_HFLIP
        const int hflip = 1;
#else
        const int hflip = 0;
#endif
        s->set_vflip(s, vflip);
        s->set_hmirror(s, hflip);
    }

    s_info.format = pixfmt;
    s_info.hw_jpeg = (pixfmt == PIXFORMAT_JPEG);
    frame_size_to_wh(fs, &s_info.width, &s_info.height);

    s_ready = true;
    APP_LOGI(TAG, "摄像头就绪 %ux%u fmt=%d %s 质量=%u",
             s_info.width, s_info.height, (int)pixfmt,
             s_info.hw_jpeg ? "硬件JPEG" : "软件JPEG", s_quality);
    return ESP_OK;
}

bool camera_hal_ready(void)
{
    return s_ready;
}

esp_err_t camera_hal_recover(void)
{
    if (s_ready) {
        esp_camera_deinit();
        s_ready = false;
        vTaskDelay(pdMS_TO_TICKS(50));   /* 给 SCCB/DMA 一点收尾时间 */
    }
    APP_LOGW(TAG, "重建摄像头…");
    return camera_hal_init();
}

void camera_hal_info(camera_info_t *out)
{
    if (out) *out = s_info;
}

void camera_hal_set_quality(uint8_t quality)
{
    if (quality < 6) quality = 6;
    if (quality > 40) quality = 40;
    s_quality = quality;
    sensor_t *s = esp_camera_sensor_get();
    if (s && s->set_quality) {
        s->set_quality(s, quality);
    }
    APP_LOGI(TAG, "JPEG 质量调整为 %u", quality);
}

uint8_t camera_hal_quality(void)
{
    return s_quality;
}
