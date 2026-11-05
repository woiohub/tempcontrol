/*
 * app_config —— 配置单一真源（NVS 持久化 + 出厂默认值来自 Kconfig）
 *
 * 本工程是**温控节点**：只保存「链路 + 串口」参数。
 * 摄像头、帧率、画质、温度换算参数都不在这里，也不在本固件的任何地方。
 *
 * 约定：
 *  - 任何模块禁止直接持有可变配置；用 app_config_snapshot() 取副本；
 *  - 写入路径只有 app_config_apply_tlv()，内部完成校验 → RAM 更新 → 落 NVS；
 *  - 校验失败返回 ESP_ERR_INVALID_ARG，调用方负责回 RES_INVALID_PARAM。
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include "esp_err.h"

#define APP_CFG_MAGIC   0x53544F56u  /* "STOV" */
#define APP_CFG_VER     4            /* 4：温控节点独立配置（去掉视频字段） */
#define APP_FW_MAJOR    0
#define APP_FW_MINOR    3            /* 0.3.0：温控功能从摄像头节点拆出来 */
#define APP_FW_PATCH    0

#define APP_CAP_TEMP    0x0002
#define APP_CAP_FLAME   0x0004
#define APP_CAP_BLE     0x0008
#define APP_CAP_SNIFF   0x0010

/* 能力位随 HELLO 上报，上位机据此认出"这是温控节点"，不靠连接先后猜 */
#define APP_CAPS        (APP_CAP_TEMP | APP_CAP_FLAME | APP_CAP_BLE | APP_CAP_SNIFF)

typedef struct {
    char     wifi_ssid[33];
    char     wifi_pass[65];
    char     host_ip[16];          /* 上位机地址（设备是客户端） */
    uint16_t ctrl_port;            /* 控制通道端口，默认 8888 */
    uint32_t uart_baud;            /* 灶台温控模块波特率 */
} app_config_t;

esp_err_t app_config_init(void);

/* 取当前配置副本（线程安全） */
void app_config_snapshot(app_config_t *out);

/* 用 TLV 部分更新：只处理出现的 tag，全部校验通过才提交 */
esp_err_t app_config_apply_tlv(const uint8_t *tlv, uint16_t len);

/* 写入 NVS；失败回滚 RAM 到上一份已持久化配置 */
esp_err_t app_config_save(void);

/* 恢复出厂默认（不自动保存） */
void app_config_reset_defaults(void);
