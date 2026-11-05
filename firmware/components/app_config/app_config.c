#include "app_config.h"
#include "proto.h"

#include <string.h>
#include "esp_log.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "sdkconfig.h"

static const char *TAG = "cfg";
static const char *NVS_NS  = "stove";
static const char *NVS_KEY = "cfg";

typedef struct {
    uint32_t magic;
    uint16_t ver;
    uint16_t rsv;
    app_config_t cfg;
    uint32_t crc;      /* 覆盖 magic..cfg */
} cfg_blob_t;

static app_config_t     s_cfg;
static app_config_t     s_saved;      /* 最后一次成功落盘的值，用于回滚 */
static SemaphoreHandle_t s_lock;

static void set_defaults(app_config_t *c)
{
    memset(c, 0, sizeof(*c));
    strncpy(c->wifi_ssid, CONFIG_APP_WIFI_SSID, sizeof(c->wifi_ssid) - 1);
    strncpy(c->wifi_pass, CONFIG_APP_WIFI_PASSWORD, sizeof(c->wifi_pass) - 1);
    strncpy(c->host_ip,   CONFIG_APP_HOST_IP,     sizeof(c->host_ip) - 1);
    c->ctrl_port     = CONFIG_APP_CTRL_PORT;
    c->video_port    = CONFIG_APP_VIDEO_PORT;
    c->fps           = CONFIG_APP_MASTER_FPS;
    c->jpeg_quality  = CONFIG_APP_CAM_JPEG_QUALITY;
}

static bool config_sane(const app_config_t *c)
{
    if (c->ctrl_port < 1024 || c->video_port < 1024) return false;
    if (c->ctrl_port == c->video_port) return false;
    if (c->fps < 1 || c->fps > 30) return false;
    if (c->jpeg_quality < 6 || c->jpeg_quality > 40) return false;
    if (c->wifi_ssid[sizeof(c->wifi_ssid) - 1] != '\0') return false;
    if (c->wifi_pass[sizeof(c->wifi_pass) - 1] != '\0') return false;
    if (c->host_ip[sizeof(c->host_ip) - 1] != '\0') return false;
    return true;
}

static esp_err_t load_from_nvs(app_config_t *out)
{
    nvs_handle_t h;
    esp_err_t err = nvs_open(NVS_NS, NVS_READONLY, &h);
    if (err != ESP_OK) {
        return err;
    }
    cfg_blob_t blob;
    size_t sz = sizeof(blob);
    err = nvs_get_blob(h, NVS_KEY, &blob, &sz);
    nvs_close(h);
    if (err != ESP_OK) {
        return err;
    }
    if (sz != sizeof(blob) || blob.magic != APP_CFG_MAGIC || blob.ver != APP_CFG_VER) {
        ESP_LOGW(TAG, "NVS 配置版本不匹配，回退默认值");
        return ESP_ERR_INVALID_VERSION;
    }
    uint32_t crc = proto_crc16((const uint8_t *)&blob, sizeof(blob) - sizeof(uint32_t));
    /* proto_crc16 只有 16 位，这里补一次 32 位混合校验，避免结构体被截断后仍通过 */
    uint32_t crc32 = crc;
    const uint8_t *p = (const uint8_t *)&blob;
    for (size_t i = 0; i < sizeof(blob) - sizeof(uint32_t); i++) {
        crc32 = (crc32 * 33u) ^ p[i];
    }
    if (crc32 != blob.crc) {
        ESP_LOGW(TAG, "NVS 配置校验失败，回退默认值");
        return ESP_ERR_INVALID_CRC;
    }
    if (!config_sane(&blob.cfg)) {
        ESP_LOGW(TAG, "NVS 配置越界，回退默认值");
        return ESP_ERR_INVALID_ARG;
    }
    *out = blob.cfg;
    return ESP_OK;
}

esp_err_t app_config_init(void)
{
    if (!s_lock) {
        s_lock = xSemaphoreCreateMutex();
        if (!s_lock) return ESP_ERR_NO_MEM;
    }
    set_defaults(&s_cfg);
    esp_err_t err = load_from_nvs(&s_cfg);
    if (err != ESP_OK) {
        s_cfg.fps        = CONFIG_APP_MASTER_FPS;  /* 未持久化时强制跟随 Kconfig */
        ESP_LOGI(TAG, "使用出厂默认配置 (ssid='%s')", s_cfg.wifi_ssid);
    } else {
        ESP_LOGI(TAG, "已加载 NVS 配置 (ssid='%s' fps=%u)", s_cfg.wifi_ssid, s_cfg.fps);
    }
    s_saved = s_cfg;
    return ESP_OK;
}

void app_config_snapshot(app_config_t *out)
{
    if (!out) return;
    if (s_lock) xSemaphoreTake(s_lock, portMAX_DELAY);
    *out = s_cfg;
    if (s_lock) xSemaphoreGive(s_lock);
}

esp_err_t app_config_save(void)
{
    if (s_lock) xSemaphoreTake(s_lock, portMAX_DELAY);

    cfg_blob_t blob;
    memset(&blob, 0, sizeof(blob));
    blob.magic = APP_CFG_MAGIC;
    blob.ver   = APP_CFG_VER;
    blob.cfg   = s_cfg;
    uint32_t crc = proto_crc16((const uint8_t *)&blob, sizeof(blob) - sizeof(uint32_t));
    const uint8_t *p = (const uint8_t *)&blob;
    for (size_t i = 0; i < sizeof(blob) - sizeof(uint32_t); i++) {
        crc = (crc * 33u) ^ p[i];
    }
    blob.crc = crc;

    nvs_handle_t h;
    esp_err_t err = nvs_open(NVS_NS, NVS_READWRITE, &h);
    if (err == ESP_OK) {
        err = nvs_set_blob(h, NVS_KEY, &blob, sizeof(blob));
        if (err == ESP_OK) err = nvs_commit(h);
        nvs_close(h);
    }
    if (err == ESP_OK) {
        s_saved = s_cfg;
        ESP_LOGI(TAG, "配置已写入 NVS");
    } else {
        ESP_LOGE(TAG, "配置写入失败: %s，回滚 RAM", esp_err_to_name(err));
        s_cfg = s_saved;
    }
    if (s_lock) xSemaphoreGive(s_lock);
    return err;
}

void app_config_reset_defaults(void)
{
    if (s_lock) xSemaphoreTake(s_lock, portMAX_DELAY);
    set_defaults(&s_cfg);
    if (s_lock) xSemaphoreGive(s_lock);
}

/* ---------------- TLV 部分更新 ---------------- */
esp_err_t app_config_apply_tlv(const uint8_t *tlv, uint16_t len)
{
    if (!tlv || !len) return ESP_ERR_INVALID_ARG;

    app_config_t next;
    app_config_snapshot(&next);
    bool touched = false;

    uint8_t u8;
    uint16_t u16;
    char tmp[128];

    if (tlv_has_str(tlv, len, TAG_CFG_WIFI_SSID, tmp, sizeof(tmp))) {
        strncpy(next.wifi_ssid, tmp, sizeof(next.wifi_ssid) - 1);
        next.wifi_ssid[sizeof(next.wifi_ssid) - 1] = '\0';
        touched = true;
    }
    if (tlv_has_str(tlv, len, TAG_CFG_WIFI_PASS, tmp, sizeof(tmp))) {
        strncpy(next.wifi_pass, tmp, sizeof(next.wifi_pass) - 1);
        next.wifi_pass[sizeof(next.wifi_pass) - 1] = '\0';
        touched = true;
    }
    if (tlv_has_str(tlv, len, TAG_CFG_HOST_IP, tmp, sizeof(tmp))) {
        strncpy(next.host_ip, tmp, sizeof(next.host_ip) - 1);
        next.host_ip[sizeof(next.host_ip) - 1] = '\0';
        touched = true;
    }
    if (tlv_find_u16(tlv, len, TAG_CFG_CTRL_PORT, &u16))  { next.ctrl_port  = u16; touched = true; }
    if (tlv_find_u16(tlv, len, TAG_CFG_VIDEO_PORT, &u16)) { next.video_port = u16; touched = true; }
    if (tlv_find_u16(tlv, len, TAG_CFG_FPS, &u16))        { next.fps        = u16; touched = true; }
    if (tlv_find_u8 (tlv, len, TAG_CFG_JPEG_Q, &u8))      { next.jpeg_quality = u8; touched = true; }

    /* 本项目只处理摄像头相关配置；其它 tag（温控/安全语义）不认，直接忽略 */
    if (!touched) {
        return ESP_ERR_NOT_SUPPORTED;
    }
    if (!config_sane(&next)) {
        ESP_LOGE(TAG, "配置校验失败，拒绝写入");
        return ESP_ERR_INVALID_ARG;
    }
    if (s_lock) xSemaphoreTake(s_lock, portMAX_DELAY);
    s_cfg = next;
    if (s_lock) xSemaphoreGive(s_lock);
    return ESP_OK;
}
