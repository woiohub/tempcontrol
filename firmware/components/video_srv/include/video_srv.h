/*
 * video_srv —— 采集 + JPEG 编码 + 视频通道（端口默认 8889）
 *
 * 连接方向：**设备是客户端**，主动连接上位机的视频端口；断开后退避重连。
 * 与 V0.1 的"设备监听"相反，理由见 docs/接口设计文档.md §1。
 *
 * 帧格式（24 字节头 + JPEG 载荷，小端序）：
 *   0  u16 magic = 0xC0DE
 *   2  u8  ver   = 1
 *   3  u8  flags bit0=unix_ms 有效 bit1=硬件JPEG
 *   4  u32 seq
 *   8  u32 boot_ms
 *  12  u32 unix_ms
 *  16  u32 payload_len
 *  20  u16 hdr_crc16
 *  22  u16 reserved
 *
 * 延迟策略：采集/编码任务与发送任务解耦，中间只有一个"最新帧"槽位。
 * 发送端慢于采集端时旧帧被直接覆盖（drop_count 递增），绝不阻塞采集。
 *
 * 空闲策略：没有客户端时不编码（软件 JPEG 是 S3 上最贵的操作），
 * 只把驱动里的帧取走再归还，让 CPU 留给采集与串口转发。
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include "esp_err.h"

#define VIDEO_MAGIC     0xC0DEu
#define VIDEO_VERSION   1
#define VIDEO_HDR_LEN   24

#define VIDEO_FLAG_UNIX_VALID   (1u << 0)
#define VIDEO_FLAG_HW_JPEG      (1u << 1)

/* 运行统计：心跳日志与遥测共用，便于把"空闲"与"卡死"区分开 */
typedef struct {
    float    fps_actual;
    uint32_t captured;      /* 从驱动取到的帧数（含未编码） */
    uint32_t encoded;       /* 实际做 JPEG 编码的帧数 */
    uint32_t sent;          /* 成功发出的帧数 */
    uint32_t drop;          /* 槽位被覆盖的帧数 */
    uint32_t err;           /* 取帧失败 / 编码失败 / 发送失败 */
    bool     client;
} video_srv_stats_t;

esp_err_t video_srv_start(const char *host_ip, uint16_t port, uint16_t fps);
void      video_srv_set_fps(uint16_t fps);

/* 配网写入新 host/video 后热更新视频目标，无需重启（E-063） */
void      video_srv_set_target(const char *host_ip, uint16_t port);
bool      video_srv_client_connected(void);
void      video_srv_stats(video_srv_stats_t *out);
