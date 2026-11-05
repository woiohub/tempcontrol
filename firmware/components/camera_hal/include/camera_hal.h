/*
 * camera_hal —— 摄像头初始化抽象（引脚全部来自 Kconfig）
 *
 * 参考 video_stream_server 的实现，差异点：
 *  - 引脚不再依赖 camera_pin.h（原工程指向不存在的本地 common_components）；
 *  - SC030IOT 只支持 YUV422，无硬件 JPEG，编码交给 video_srv 的 frame2jpg_cb；
 *  - 帧缓冲放 PSRAM，fb_count=2 + CAMERA_GRAB_LATEST，天然丢旧帧。
 */
#pragma once

#include "esp_err.h"
#include "esp_camera.h"
#include <stdbool.h>

typedef struct {
    uint16_t width;
    uint16_t height;
    bool     hw_jpeg;      /* true = 传感器直出 JPEG，无需软件编码 */
    pixformat_t format;
} camera_info_t;

esp_err_t camera_hal_init(void);

/* 重建摄像头（deinit + init）。用于取帧连续超时后的自恢复：
 * 驱动在 VSYNC/EOF 事件队列溢出时会停掉 DMA，若自身没能重启，
 * 只有重新初始化才能恢复出帧。只能在唯一消费者（采集任务）里调用。 */
esp_err_t camera_hal_recover(void);

/* 摄像头是否真正初始化成功：失败时不要启动采集任务，
 * 否则 esp_camera_fb_get() 每次要阻塞 4s 并刷屏。 */
bool camera_hal_ready(void);
void      camera_hal_info(camera_info_t *out);

/* 运行时调整 JPEG 质量 / 帧率上限（软件编码路径下有效） */
void camera_hal_set_quality(uint8_t quality);
uint8_t camera_hal_quality(void);
