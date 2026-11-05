/*
 * heater —— 灶台温控模块串口适配层（**纯转发**）
 *
 * 帧格式（实测确认，见 docs/接口设计文档.md 第 6 节）：
 *   模块 → 设备  0xBB 0x09 level 00 00 00 00 temp cksum     （9 字节，temp=摄氏度）
 *   设备 → 模块  0xCC 0x0A level left_off right_off 00 00 00 00 00 cksum（10 字节）
 *   校验：TempCommCheckSum(pData, len) = 逐字节累加取低 8 位，
 *         覆盖校验字节之前的全部字节（含帧头，可用 Kconfig 关闭）。
 *
 * 2026-11-04 真机抓包结论（E-036）：
 *   - 模块**没有**独立检火位：byte6 在未点火/大火/中火/小火四种状态下恒为 0x00；
 *   - **byte7 是温度**，模块直接给摄氏度（27 / 76 / 190 / 250），只有 1 字节量程；
 *   - 协议里的 20 字节 NTC 版本**该模块不会发**，解析保留仅作兼容。
 *
 * 职责边界（架构基线）：
 *   本层只做「拆帧 → 字段原样上抛」。**不做任何换算与判断**——
 *   不换算温度、不判档位语义、不判有没有火、不判量程、不判高温（E-038）。
 *   温度只上报原始值 + 一个「原始值是什么」的来源标记，换算由上位机完成；
 *   档位与检火字节都是模块原值，上位机自己映射成「大/中/小」和「有火/无火」。
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include "esp_err.h"

/* 模块上报的档位原值（上位机负责映射成"大/中/小"） */
#define HEATER_LEVEL_LOW    0x01
#define HEATER_LEVEL_MID    0x09
#define HEATER_LEVEL_HIGH   0x0E

/* 温度原始值的来源标记，随 TAG_TEMP_RAW 一起上报（TAG_TEMP_SRC） */
#define HEATER_TEMP_SRC_NONE 0   /* 还没收到过有效帧 */
#define HEATER_TEMP_SRC_BYTE 1   /* 9 字节帧 byte7：模块已经给摄氏度，上位机可直接用 */
#define HEATER_TEMP_SRC_NTC  2   /* 20 字节帧 byte17/18：NTC ADC 原值，需上位机按 Beta 换算 */

/* 关火灶位（CMD_FLAME_OFF 的可选 TAG_MODULE 取值） */
#define HEATER_SIDE_LEFT    0x01
#define HEATER_SIDE_RIGHT   0x02
#define HEATER_SIDE_BOTH    0x03

typedef struct {
    bool     frame_seen;
    uint8_t  level;          /* byte2 原值，不做语义解释 */
    uint8_t  flame;          /* byte6 原值（实测恒 0；语义由上位机决定） */
    bool     temp_valid;
    uint8_t  temp_source;    /* HEATER_TEMP_SRC_*，配合 temp_raw 决定怎么换算 */
    int16_t  temp_raw;       /* 温度原始值：byte7 原值，或 NTC ADC 原值 */
    uint32_t frames_ok;
    uint32_t frames_bad;
} heater_status_t;

esp_err_t heater_init(void);

void heater_get_status(heater_status_t *out);

/* 档位原值是否在协议允许集合内（0x01/0x09/0x0E）。只看取值合法性，
 * 不做"该用哪一档"的判断 —— 选档是上位机的事。 */
bool heater_level_valid(uint8_t level);

/* 档位原值 → 中文名，仅用于设备日志与 ACK 文案 */
const char *heater_level_name(uint8_t level);

/* 下发火力档位（0x01/0x09/0x0E）：纯转发，设备侧不记录、不推断 */
esp_err_t heater_set_level(uint8_t level);

/*
 * 下发关火。`side` 选左灶/右灶/双灶（byte3/byte4 置 0xAA），
 * `level` 由上位机随指令带下来、原样写进 byte2 —— 设备不自己挑档位（E-038）。
 */
esp_err_t heater_flame_off(uint8_t side, uint8_t level);

/* 串口抓包开关：开启后每个收到的字节块以 hex 打印到日志通道 */
void heater_set_sniff(bool on);

uint32_t heater_err_count(void);
