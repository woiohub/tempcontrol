/*
 * ble_prov —— 蓝牙配网（NimBLE 外设）
 *
 * 触发条件：① WiFi 连续失败次数达到 Kconfig 阈值；② 上位机连续不可达
 *   APP_PROV_HOST_TIMEOUT_SEC 秒（本节点默认 15 s，menuconfig 菜单 5 可配）。
 * 关闭条件：WiFi 失败路径在拿到 IP 后由 app_main 回收；自动兜底路径进入
 *   「保持模式」，最长 HOLD_SEC，或上位机恢复连上后由 app_main 提前关闭。
 *   ble_prov_active() 为假后配网指示灯随即熄灭。
 * 配置写入成功后通过回调把新的 host/ctrl/video 推给控制与视频通道热更新，无需重启。
 *
 * GATT 服务 0000a5a0-1234-5678-89ab-cdef12345678
 *   0000a5a1-...  配置读写：读 = 当前配置文本；写 = 提交新配置
 *   0000a5a2-...  状态读取：设备状态/错误原因
 *
 * 配置文本为行式 key=value（UTF-8），一次 ATT 写入完成，例如：
 *   ssid=MyWiFi
 *   pass=12345678
 *   host=192.168.1.10
 *   fps=15
 * 写入即提交（apply + NVS），随后设备自动重连 WiFi。
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include "esp_err.h"

typedef void (*ble_prov_applied_cb_t)(const char *host_ip, uint16_t ctrl_port,
                                     uint16_t video_port);

esp_err_t ble_prov_start(void);
void      ble_prov_stop(void);
bool      ble_prov_active(void);

/* 配置写入成功后通知上层热更新双通道目标；只存函数指针，避免组件耦合 */
void ble_prov_set_applied_cb(ble_prov_applied_cb_t cb);
/* 记录本次配网触发原因，写进 STA 状态文本的 note= */
void ble_prov_set_reason(const char *reason);
