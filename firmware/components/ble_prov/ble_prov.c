#include "ble_prov.h"
#include "app_config.h"
#include "app_state.h"
#include "wifi_mgr.h"
#include "proto.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "esp_log.h"
#include "esp_mac.h"
#include "sdkconfig.h"

#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "host/ble_hs.h"
#include "host/util/util.h"
#include "services/gap/ble_svc_gap.h"
#include "services/gatt/ble_svc_gatt.h"
#include "os/os_mbuf.h"

static const char *TAG = "ble";

#define PROV_BUF_LEN 384

/* 128 位 UUID（小端字节序，与 BLE_UUID128_INIT 约定一致） */
static const ble_uuid128_t s_svc_uuid =
    BLE_UUID128_INIT(0x78, 0x56, 0x34, 0x12, 0xEF, 0xCD, 0xAB, 0x89,
                     0x78, 0x56, 0x34, 0x12, 0xA0, 0xA5, 0x00, 0x00);
static const ble_uuid128_t s_chr_cfg_uuid =
    BLE_UUID128_INIT(0x78, 0x56, 0x34, 0x12, 0xEF, 0xCD, 0xAB, 0x89,
                     0x78, 0x56, 0x34, 0x12, 0xA1, 0xA5, 0x00, 0x00);
static const ble_uuid128_t s_chr_sta_uuid =
    BLE_UUID128_INIT(0x78, 0x56, 0x34, 0x12, 0xEF, 0xCD, 0xAB, 0x89,
                     0x78, 0x56, 0x34, 0x12, 0xA2, 0xA5, 0x00, 0x00);

static uint8_t  s_own_addr_type;
static uint16_t s_conn = BLE_HS_CONN_HANDLE_NONE;
static volatile bool s_running;
static char     s_last_error[64];
static char     s_reason[64];                 /* 本次配网触发原因，写进 note= */
static ble_prov_applied_cb_t s_applied_cb;   /* 写入成功后通知上层热更新双通道目标 */

static char s_name[24];

/* ---------------- 配置文本 <-> 结构 ---------------- */
static int build_config_text(char *out, size_t cap)
{
    app_config_t c;
    app_config_snapshot(&c);
    return snprintf(out, cap,
                    "dev=%s\nssid=%s\npass=%s\nhost=%s\nctrl=%u\nvideo=%u\nfps=%u\n"
                    "fw=%u.%u.%u\n",
                    s_name, c.wifi_ssid, c.wifi_pass, c.host_ip,
                    c.ctrl_port, c.video_port, c.fps,
                    APP_FW_MAJOR, APP_FW_MINOR, APP_FW_PATCH);
}

static int build_status_text(char *out, size_t cap)
{
    app_state_t st;
    app_state_get(&st);
    return snprintf(out, cap,
                    "state=%s\nip=%s\nssid=%s\nrssi=%d\nfw=%u.%u.%u\nerr=%s\nnote=%s\n",
                    st.wifi_connected ? "wifi_connected" : "wifi_down",
                    st.ip, st.ssid, st.rssi,
                    APP_FW_MAJOR, APP_FW_MINOR, APP_FW_PATCH,
                    s_last_error[0] ? s_last_error : "-",
                    s_reason[0] ? s_reason : "wifi_fail_or_unconfigured");
}

/* 行式 key=value 解析；成功返回 ESP_OK */
static bool tlv_append_str(uint8_t *buf, size_t cap, size_t *n, uint8_t tag, const char *s)
{
    size_t len = strlen(s);
    if (len > 255 || *n + 3 + len > cap) {
        return false;
    }
    buf[(*n)++] = tag;
    buf[(*n)++] = TLV_T_STR;
    buf[(*n)++] = (uint8_t)len;
    memcpy(buf + *n, s, len);
    *n += len;
    return true;
}

static bool tlv_append_u16(uint8_t *buf, size_t cap, size_t *n, uint8_t tag, uint16_t v)
{
    if (*n + 5 > cap) {
        return false;
    }
    buf[(*n)++] = tag;
    buf[(*n)++] = TLV_T_U16;
    buf[(*n)++] = 2;
    buf[(*n)++] = (uint8_t)(v & 0xFF);
    buf[(*n)++] = (uint8_t)(v >> 8);
    return true;
}

static esp_err_t apply_config_text(const char *text)
{
    char ssid[33] = {0}, pass[65] = {0}, host[16] = {0};
    long fps = -1, ctrl = -1, video = -1;

    char buf[PROV_BUF_LEN];
    strncpy(buf, text, sizeof(buf) - 1);
    buf[sizeof(buf) - 1] = '\0';

    char *save = NULL;
    for (char *line = strtok_r(buf, "\r\n", &save); line; line = strtok_r(NULL, "\r\n", &save)) {
        char *eq = strchr(line, '=');
        if (!eq) continue;
        *eq = '\0';
        const char *k = line;
        const char *v = eq + 1;
        if (!strcmp(k, "ssid"))       strncpy(ssid, v, sizeof(ssid) - 1);
        else if (!strcmp(k, "pass"))  strncpy(pass, v, sizeof(pass) - 1);
        else if (!strcmp(k, "host"))  strncpy(host, v, sizeof(host) - 1);
        else if (!strcmp(k, "fps"))   fps = atol(v);
        else if (!strcmp(k, "ctrl"))  ctrl = atol(v);
        else if (!strcmp(k, "video")) video = atol(v);
    }

    if (!ssid[0]) {
        snprintf(s_last_error, sizeof(s_last_error), "ssid 不能为空");
        return ESP_ERR_INVALID_ARG;
    }
    /* 先按配置结构体的字段容量校验，避免后面 TLV 组装越界 */
    if (strlen(ssid) > 32 || strlen(pass) > 64 || strlen(host) > 15) {
        snprintf(s_last_error, sizeof(s_last_error), "ssid/密码/IP 长度超限");
        return ESP_ERR_INVALID_ARG;
    }

    /* 组 TLV，复用唯一配置写入口 */
    uint8_t tlv[192];
    size_t  n = 0;
    if (!tlv_append_str(tlv, sizeof(tlv), &n, TAG_CFG_WIFI_SSID, ssid) ||
        !tlv_append_str(tlv, sizeof(tlv), &n, TAG_CFG_WIFI_PASS, pass) ||
        !tlv_append_str(tlv, sizeof(tlv), &n, TAG_CFG_HOST_IP, host)) {
        snprintf(s_last_error, sizeof(s_last_error), "配置过长");
        return ESP_ERR_INVALID_SIZE;
    }
    if (fps > 0 && !tlv_append_u16(tlv, sizeof(tlv), &n, TAG_CFG_FPS, (uint16_t)fps)) {
        return ESP_ERR_INVALID_SIZE;
    }
    if (ctrl > 0 && !tlv_append_u16(tlv, sizeof(tlv), &n, TAG_CFG_CTRL_PORT, (uint16_t)ctrl)) {
        return ESP_ERR_INVALID_SIZE;
    }
    if (video > 0 && !tlv_append_u16(tlv, sizeof(tlv), &n, TAG_CFG_VIDEO_PORT, (uint16_t)video)) {
        return ESP_ERR_INVALID_SIZE;
    }

    esp_err_t err = app_config_apply_tlv(tlv, (uint16_t)n);
    if (err == ESP_OK) err = app_config_save();
    if (err != ESP_OK) {
        snprintf(s_last_error, sizeof(s_last_error), "配置被拒绝(%d)", err);
        return err;
    }

    APP_LOGI(TAG, "配网写入成功 ssid='%s' host='%s'", ssid, host);
    /* 关键：把新 host/ctrl/video 推给控制与视频两条通道热更新。
     * 旧实现只重连 WiFi，两条通道仍持有启动时的旧 IP，于是「配网明明写成功了，
     * 设备却永远连不上新上位机」。用回调而不是直接 include 两个 srv 头文件，
     * 避免 ble_prov → ctrl_srv / video_srv 的组件耦合。 */
    app_config_t now;
    app_config_snapshot(&now);
    if (s_applied_cb) {
        s_applied_cb(now.host_ip, now.ctrl_port, now.video_port);
    }

    /* 网络栈在 app_main 启动时就已初始化，这里只切凭据并发起连接 */
    wifi_mgr_connect(ssid, pass);
    snprintf(s_last_error, sizeof(s_last_error), "-");
    return ESP_OK;
}

/* ---------------- GATT ---------------- */
static int gatt_access(uint16_t conn, uint16_t attr, struct ble_gatt_access_ctxt *ctxt, void *arg)
{
    (void)conn;
    (void)attr;

    if (ctxt->op == BLE_GATT_ACCESS_OP_READ_CHR) {
        char txt[PROV_BUF_LEN];
        int len = (arg == (void *)1) ? build_status_text(txt, sizeof(txt))
                                     : build_config_text(txt, sizeof(txt));
        if (os_mbuf_append(ctxt->om, txt, len) != 0) {
            return BLE_ATT_ERR_INSUFFICIENT_RES;
        }
        return 0;
    }

    if (ctxt->op == BLE_GATT_ACCESS_OP_WRITE_CHR) {
        uint16_t len = OS_MBUF_PKTLEN(ctxt->om);
        if (len == 0 || len >= PROV_BUF_LEN) {
            return BLE_ATT_ERR_INVALID_ATTR_VALUE_LEN;
        }
        char txt[PROV_BUF_LEN];
        if (os_mbuf_copydata(ctxt->om, 0, len, txt) != 0) {
            return BLE_ATT_ERR_UNLIKELY;
        }
        txt[len] = '\0';
        if (apply_config_text(txt) != ESP_OK) {
            return BLE_ATT_ERR_UNLIKELY;
        }
        return 0;
    }
    return BLE_ATT_ERR_UNLIKELY;
}

static const struct ble_gatt_svc_def s_svcs[] = {
    {
        .type = BLE_GATT_SVC_TYPE_PRIMARY,
        .uuid = &s_svc_uuid.u,
        .characteristics = (struct ble_gatt_chr_def[]) {
            {
                .uuid = &s_chr_cfg_uuid.u,
                .access_cb = gatt_access,
                .arg = (void *)0,
                .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_WRITE,
            },
            {
                .uuid = &s_chr_sta_uuid.u,
                .access_cb = gatt_access,
                .arg = (void *)1,
                .flags = BLE_GATT_CHR_F_READ,
            },
            { 0 }
        },
    },
    { 0 }
};

/* ---------------- GAP ---------------- */
static void advertise(void);

static int gap_event(struct ble_gap_event *event, void *arg)
{
    switch (event->type) {
    case BLE_GAP_EVENT_CONNECT:
        if (event->connect.status == 0) {
            s_conn = event->connect.conn_handle;
            APP_LOGI(TAG, "上位机已连接蓝牙");
        } else {
            advertise();
        }
        break;
    case BLE_GAP_EVENT_DISCONNECT:
        s_conn = BLE_HS_CONN_HANDLE_NONE;
        APP_LOGW(TAG, "蓝牙断开，重新广播");
        advertise();
        break;
    case BLE_GAP_EVENT_ADV_COMPLETE:
        advertise();
        break;
    default:
        break;
    }
    return 0;
}

static void advertise(void)
{
    struct ble_hs_adv_fields fields;
    memset(&fields, 0, sizeof(fields));
    fields.flags = BLE_HS_ADV_F_DISC_GEN | BLE_HS_ADV_F_BREDR_UNSUP;
    fields.name = (uint8_t *)s_name;
    fields.name_len = (uint8_t)strlen(s_name);
    fields.name_is_complete = 1;

    const char *rsp_name = NULL;
    int rc = ble_gap_adv_set_fields(&fields);
    if (rc == BLE_HS_EMSGSIZE && s_name[0]) {
        /* 设备名过长，adv 放不下：adv 只留 flags，名字退到 scan response */
        APP_LOGW(TAG, "设备名过长，广播字段装不下，改由 scan response 携带");
        memset(&fields, 0, sizeof(fields));
        fields.flags = BLE_HS_ADV_F_DISC_GEN | BLE_HS_ADV_F_BREDR_UNSUP;
        rc = ble_gap_adv_set_fields(&fields);
        rsp_name = s_name;
    }
    if (rc != 0) {
        APP_LOGE(TAG, "设置广播字段失败 rc=%d", rc);
        return;
    }

    /*
     * scan response 声明我方 128 位服务 UUID。
     * 上位机据此判定"这是灶台设备"，不再依赖广播名——Windows 上未配对设备的
     * BLEDevice.name 常常为空，只靠名字会导致整屏「(未命名)」(见 E-019)。
     * adv 主体保持 31 字节内：flags(3) + 完整名(≤24)。UUID 18 字节放 scan rsp。
     */
    struct ble_hs_adv_fields rsp;
    memset(&rsp, 0, sizeof(rsp));
    rsp.uuids128 = &s_svc_uuid;
    rsp.num_uuids128 = 1;
    rsp.uuids128_is_complete = 1;
    if (rsp_name) {
        /* 18(UUID) + 2(AD 头) + 9(名) = 29，仍在 31 字节上限内 */
        char short_name[10];
        size_t cn = strlen(rsp_name);
        if (cn > sizeof(short_name) - 1) cn = sizeof(short_name) - 1;
        memcpy(short_name, rsp_name, cn);
        short_name[cn] = '\0';
        rsp.name = (uint8_t *)short_name;
        rsp.name_len = (uint8_t)cn;
        rsp.name_is_complete = 1;
    }
    rc = ble_gap_adv_rsp_set_fields(&rsp);
    if (rc != 0) {
        APP_LOGW(TAG, "设置 scan response 失败 rc=%d（设备名过长时会丢识别 UUID）", rc);
    }

    struct ble_gap_adv_params params;
    memset(&params, 0, sizeof(params));
    params.conn_mode = BLE_GAP_CONN_MODE_UND;
    params.disc_mode = BLE_GAP_DISC_MODE_GEN;
    rc = ble_gap_adv_start(s_own_addr_type, NULL, BLE_HS_FOREVER, &params, gap_event, NULL);
    if (rc != 0) {
        APP_LOGE(TAG, "启动广播失败 rc=%d", rc);
    }
}

static void on_sync(void)
{
    ble_hs_util_ensure_addr(0);
    ble_hs_id_infer_auto(0, &s_own_addr_type);
    advertise();
    APP_LOGI(TAG, "蓝牙就绪，广播名 '%s'", s_name);
}

static void on_reset(int reason)
{
    APP_LOGE(TAG, "蓝牙协议栈复位 reason=%d", reason);
}

static void host_task(void *param)
{
    nimble_port_run();
    nimble_port_freertos_deinit();
}

/* ---------------- 对外 ---------------- */
void ble_prov_set_applied_cb(ble_prov_applied_cb_t cb)
{
    s_applied_cb = cb;
}

void ble_prov_set_reason(const char *reason)
{
    if (!reason || !reason[0]) {
        s_reason[0] = '\0';
        return;
    }
    snprintf(s_reason, sizeof(s_reason), "%s", reason);
    APP_LOGI(TAG, "本次配网触发原因：%s", s_reason);
}

esp_err_t ble_prov_start(void)
{
    if (s_running) return ESP_OK;

    uint8_t mac[6] = {0};
    esp_read_mac(mac, ESP_MAC_WIFI_STA);

    /* 前缀留出 "-XXYY" 5 字节，保证广播名 + 后缀不超过 22 字节（adv 31 字节上限） */
    const char *base = CONFIG_APP_DEVICE_NAME;
    if (!base || !base[0]) {
        base = "stove";
    }
    char prefix[18];
    size_t blen = strlen(base);
    if (blen > sizeof(prefix) - 1) blen = sizeof(prefix) - 1;
    memcpy(prefix, base, blen);
    prefix[blen] = '\0';
    snprintf(s_name, sizeof(s_name), "%s-%02X%02X", prefix, mac[4], mac[5]);
    s_last_error[0] = '\0';

    esp_err_t err = nimble_port_init();
    if (err != ESP_OK) {
        APP_LOGE(TAG, "nimble 初始化失败: %s", esp_err_to_name(err));
        return err;
    }

    ble_hs_cfg.sync_cb  = on_sync;
    ble_hs_cfg.reset_cb = on_reset;

    ble_svc_gap_init();
    ble_svc_gatt_init();
    ble_gatts_count_cfg(s_svcs);
    ble_gatts_add_svcs(s_svcs);
    ble_svc_gap_device_name_set(s_name);

    s_running = true;
    nimble_port_freertos_init(host_task);
    app_state_set_ble(true);
    APP_LOGI(TAG, "蓝牙配网已开启");
    return ESP_OK;
}

void ble_prov_stop(void)
{
    if (!s_running) return;
    s_running = false;

    /* 必须在非 host task 上下文调用（app_main），否则 nimble_port_stop 会死等 */
    if (s_conn != BLE_HS_CONN_HANDLE_NONE) {
        ble_gap_terminate(s_conn, BLE_ERR_REM_USER_CONN_TERM);
        s_conn = BLE_HS_CONN_HANDLE_NONE;
    }
    ble_gap_adv_stop();
    nimble_port_stop();
    nimble_port_deinit();

    app_state_set_ble(false);
    APP_LOGI(TAG, "蓝牙配网已关闭，内存已释放");
}

bool ble_prov_active(void)
{
    return s_running;
}
