/*
 * ble_prov —— 蓝牙配网（NimBLE 外设）
 *
 * 触发条件：WiFi 连续失败次数达到 Kconfig 阈值（由 wifi_mgr 回调）。
 * 关闭条件：拿到 IP 后由 app_main 调用 ble_prov_stop()，释放协议栈内存。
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

#include <stdbool.h>
#include "esp_err.h"

esp_err_t ble_prov_start(void);
void      ble_prov_stop(void);
bool      ble_prov_active(void);
