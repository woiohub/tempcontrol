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
 * 职责边界（架构基线，v2.8 起）：
 *   本层只做「拆帧 → 温度处理 → 字段上抛」。**温度的解释权归设备**：
 *   1 字节温度越过 255℃ 会回绕成「真实温度-255」，设备在这里做累加补偿，
 *   输出补偿后的真实摄氏度 `temp_c`；20 字节兼容帧的 NTC ADC 也在本层换算。
 *   上位机**只接收、显示、保存 `temp_c`**，不再持有换算/回绕/饱和/`temp_raw` 逻辑（E-065）。
 *   不判档位语义、不判有没有火、不判高温；这些仍由上位机决定（E-038）。
 *
 *   v2.9 起另有一层**链路级**闭环：下发的档位帧会等模块 byte2 回显确认，
 *   未确认则在可配窗口内有界补发同一帧（E-066）。这不是策略判断 ——
 *   设备仍不挑档、不持久化档位、断链不动作，只保证上位机指定的帧被采纳。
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

/* 模块温度是 1 字节（0~255℃）。越过 255 时上报值回绕成「真实温度 - 步长」，
 * 补偿逻辑在 heater.c（E-065）；步长由 CONFIG_APP_HEATER_TEMP_WRAP_STEP 配置。
 * 号段说明：0x10 现在是 TAG_TEMP_C（i16，真实摄氏度），不是温度原始值。 */

/* 关火灶位（CMD_FLAME_OFF 的可选 TAG_MODULE 取值） */
#define HEATER_SIDE_LEFT    0x01
#define HEATER_SIDE_RIGHT   0x02
#define HEATER_SIDE_BOTH    0x03

typedef struct {
    bool     frame_seen;
    uint8_t  level;          /* byte2 原值，不做语义解释 */
    uint8_t  flame;          /* byte6 原值（实测恒 0；语义由上位机决定） */
    bool     temp_valid;    /* 是否收到过有效温度帧 */
    int16_t  temp_c;        /* **补偿后的真实摄氏度**（上位机唯一温度字段） */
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

/* 下发火力档位（0x01/0x09/0x0E）：纯转发，设备侧不记录、不推断。
 * 写帧成功即返回（COMMAND_ACK 只证明字节进了 UART）；随后由 heater 层的
 * 回显确认闭环负责「模块采纳了吗 / 要不要补发」，结果打在设备日志里（E-066）。
 * 窗口 / 间隔 / 次数见 menuconfig 菜单 2，窗口设 0 可关闭闭环。 */
esp_err_t heater_set_level(uint8_t level);

/*
 * 下发关火。`side` 选左灶/右灶/双灶（byte3/byte4 置 0xAA），
 * `level` 由上位机随指令带下来、原样写进 byte2 —— 设备不自己挑档位（E-038）。
 */
esp_err_t heater_flame_off(uint8_t side, uint8_t level);

/* 串口抓包开关：开启后每个收到的字节块以 hex 打印到日志通道 */
void heater_set_sniff(bool on);

uint32_t heater_err_count(void);
