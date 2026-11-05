/*
 * app_config —— 配置单一真源（NVS 持久化 + 出厂默认值来自 Kconfig）
 *
 * 本工程是**摄像头节点**：只保存「链路 + 采集」参数。
 * 灶台温控相关的一切（串口、档位、温度标定）不在这里，也不在本固件的任何地方。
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
#define APP_CFG_VER     4            /* 4：摄像头节点独立配置（去掉温控字段） */
#define APP_FW_MAJOR    0
#define APP_FW_MINOR    3            /* 0.3.0：温控功能拆分到 firmware_heater */
#define APP_FW_PATCH    0

#define APP_CAP_VIDEO   0x0001
#define APP_CAP_BLE     0x0008

/* 能力位随 HELLO 上报，上位机据此认出"这是摄像头节点"，不靠连接先后猜 */
#define APP_CAPS        (APP_CAP_VIDEO | APP_CAP_BLE)

typedef struct {
    char     wifi_ssid[33];
    char     wifi_pass[65];
    char     host_ip[16];          /* 上位机地址（设备是客户端） */
    uint16_t ctrl_port;
    uint16_t video_port;
    uint16_t fps;                  /* 采集帧率 */
    uint8_t  jpeg_quality;         /* 软件 JPEG 质量（值越大压缩越狠） */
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
