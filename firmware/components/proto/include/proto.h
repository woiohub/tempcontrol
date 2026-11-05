/*
 * proto —— 上下位机统一应用层协议（包头 + TLV 载荷）
 *
 * 设计约束：
 *  - 固定 12 字节包头，小端序，头 CRC 覆盖前 10 字节；
 *  - 载荷为 TLV 序列，新增字段只需新增 tag，两端解析器无需改动；
 *  - 控制通道（8888）与视频通道（8889）共用同一套 tag / 消息类型语义，
 *    视频通道复用 PROTO_* 常量但使用独立 24 字节帧头（见 video_srv.h）。
 */
#pragma once

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
#include "esp_err.h"

#define PROTO_MAGIC        0xA55A
#define PROTO_VERSION      1
#define PROTO_HDR_LEN      12
#define PROTO_MAX_PAYLOAD  512

/* ---------------- 消息类型 ---------------- */
typedef enum {
    MSG_HELLO           = 0x01,
    MSG_HELLO_ACK       = 0x02,
    MSG_TELEMETRY       = 0x10,
    MSG_COMMAND         = 0x20,
    MSG_COMMAND_ACK     = 0x21,
    MSG_GET_CONFIG      = 0x30,
    MSG_SET_CONFIG      = 0x31,
    MSG_CONFIG_SNAPSHOT = 0x32,
    MSG_PING            = 0x40,
    MSG_PONG            = 0x41,
    MSG_EVENT           = 0x50,
    MSG_LOG             = 0x60,
    MSG_TIME_SYNC       = 0x70,
    MSG_TIME_SYNC_ACK   = 0x71,
} proto_msg_t;

/* ---------------- TLV 值类型 ---------------- */
enum {
    TLV_T_U8    = 0x01,
    TLV_T_I16   = 0x02,
    TLV_T_U16   = 0x03,
    TLV_T_I32   = 0x04,
    TLV_T_U32   = 0x05,
    TLV_T_U64   = 0x06,
    TLV_T_F32   = 0x07,
    TLV_T_STR   = 0x08,
    TLV_T_BYTES = 0x09,
};

/* ---------------- 标签表（全局唯一命名空间） ---------------- */
enum {
    /* 握手 / 通用 */
    TAG_PROTO_VER   = 0x01,
    TAG_FW_MAJOR    = 0x02,
    TAG_FW_MINOR    = 0x03,
    TAG_FW_PATCH    = 0x04,
    TAG_CAPS        = 0x05,
    TAG_DEV_ID      = 0x06,
    TAG_CMD         = 0x08,
    TAG_RESULT      = 0x09,
    TAG_MSG         = 0x0A,
    TAG_EVENT       = 0x0B,
    TAG_LEVEL_LOG   = 0x0C,
    TAG_MODULE      = 0x0D,   /* 日志来源模块名（MSG_LOG） */

    /* 遥测（本节点只有视频链路，温度/档位由温控节点上报） */
    TAG_FPS_ACTUAL  = 0x14,
    TAG_RSSI        = 0x15,
    TAG_DROP_COUNT  = 0x16,
    TAG_SEND_ERR    = 0x17,
    TAG_UPTIME_MS   = 0x18,
    TAG_BOOT_MS     = 0x19,
    TAG_UNIX_MS     = 0x1A,
    TAG_WIFI_SSID   = 0x1C,
    TAG_IP_ADDR     = 0x1D,
    TAG_HOST_UNIX   = 0x20,

    /* 配置项（SET_CONFIG 可部分下发） */
    TAG_CFG_WIFI_SSID   = 0x30,
    TAG_CFG_WIFI_PASS   = 0x31,
    TAG_CFG_HOST_IP     = 0x32,
    TAG_CFG_CTRL_PORT   = 0x33,
    TAG_CFG_VIDEO_PORT  = 0x34,
    TAG_CFG_FPS         = 0x35,
    TAG_CFG_JPEG_Q      = 0x37,
};

/* 主动事件码（MSG_EVENT 的 TAG_EVENT 取值，独立命名空间） */
enum {
    EVT_WIFI_UP         = 0x01,
    EVT_WIFI_DOWN       = 0x02,
    EVT_BLE_ON          = 0x03,
    EVT_BLE_OFF         = 0x04,
    EVT_CFG_SAVED       = 0x07,
};

/* ---------------- 指令码 ---------------- */
enum {
    CMD_SET_STREAM      = 0x05,   /* 运行时调整帧率与 JPEG 质量 */
    CMD_SAVE_CONFIG     = 0x08,
    CMD_REBOOT          = 0x09,
};

/* ---------------- 结果码 ---------------- */
enum {
    RES_OK              = 0,
    RES_INVALID_PARAM   = 1,
    RES_UART_TIMEOUT    = 2,
    RES_UART_CRC        = 3,
    RES_NVS             = 4,
    RES_BUSY            = 5,
    RES_UNSUPPORTED     = 6,
    RES_NOT_READY       = 7,
};

/* ---------------- TLV 写入器 ---------------- */
typedef struct {
    uint8_t *buf;
    size_t   cap;
    size_t   len;
    bool     ovf;
} tlv_w_t;

void      tlv_w_init(tlv_w_t *w, uint8_t *buf, size_t cap);
void      tlv_put_u8 (tlv_w_t *w, uint8_t tag, uint8_t  v);
void      tlv_put_i16(tlv_w_t *w, uint8_t tag, int16_t  v);
void      tlv_put_u16(tlv_w_t *w, uint8_t tag, uint16_t v);
void      tlv_put_i32(tlv_w_t *w, uint8_t tag, int32_t  v);
void      tlv_put_u32(tlv_w_t *w, uint8_t tag, uint32_t v);
void      tlv_put_u64(tlv_w_t *w, uint8_t tag, uint64_t v);
void      tlv_put_f32(tlv_w_t *w, uint8_t tag, float    v);
void      tlv_put_str(tlv_w_t *w, uint8_t tag, const char *s);
void      tlv_put_bytes(tlv_w_t *w, uint8_t tag, const void *p, uint8_t n);

/* ---------------- TLV 读取器 ---------------- */
typedef struct {
    const uint8_t *buf;
    size_t         len;
    size_t         pos;
} tlv_r_t;

void tlv_r_init(tlv_r_t *r, const uint8_t *buf, size_t len);
bool tlv_next(tlv_r_t *r, uint8_t *tag, uint8_t *type, const uint8_t **val, uint8_t *vlen);

/* 只读查找（不消耗迭代器），找到返回 true；类型不匹配返回 false */
bool tlv_find    (const uint8_t *buf, size_t len, uint8_t tag, uint8_t type,
                  const uint8_t **val, uint8_t *vlen);
bool tlv_find_u8 (const uint8_t *buf, size_t len, uint8_t tag, uint8_t  *out);
bool tlv_find_u16(const uint8_t *buf, size_t len, uint8_t tag, uint16_t *out);
bool tlv_find_u32(const uint8_t *buf, size_t len, uint8_t tag, uint32_t *out);
bool tlv_find_i16(const uint8_t *buf, size_t len, uint8_t tag, int16_t  *out);
bool tlv_find_f32(const uint8_t *buf, size_t len, uint8_t tag, float    *out);
bool tlv_find_u64(const uint8_t *buf, size_t len, uint8_t tag, uint64_t *out);
/* 字符串：dst 保证以 '\0' 结尾，超长截断；返回写入长度 */
int  tlv_find_str(const uint8_t *buf, size_t len, uint8_t tag, char *dst, size_t dst_cap);
/* 字符串：存在即返回 true（含空串），内容尽力拷贝 */
bool tlv_has_str(const uint8_t *buf, size_t len, uint8_t tag, char *dst, size_t dst_cap);

/* ---------------- 报文构造 / 解析 ---------------- */
uint16_t proto_crc16(const uint8_t *data, size_t len);

/* 将包头写入 out（out 至少 PROTO_HDR_LEN），返回包头长度 */
size_t proto_write_header(uint8_t *out, uint8_t type, uint32_t seq, uint16_t payload_len);

/* 一次性构造完整报文，返回总长度；0 表示缓冲不足 */
size_t proto_build(uint8_t *out, size_t cap, uint8_t type, uint32_t seq, const tlv_w_t *payload);

/* 校验并解析包头，返回 ESP_OK 表示有效 */
esp_err_t proto_decode_header(const uint8_t hdr[PROTO_HDR_LEN], uint8_t *type,
                              uint32_t *seq, uint16_t *payload_len);
