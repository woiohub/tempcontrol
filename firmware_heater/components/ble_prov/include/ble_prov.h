/*
 * ble_prov —— 蓝牙配网（NimBLE 外设）
 *
 * 触发条件（四选一，见 main/Kconfig.projbuild 第 5 节）：
 *   ① 未配置 WiFi；② WiFi 连续失败达阈值（wifi_mgr 回调）；
 *   ③ 上位机连续不可达超时（解决「WiFi 没变、上位机换 IP」的死锁）；
 *   ④ 手动：EN 复位键窗口内连按 N 次，或 GPIO 按键长按 5 秒。
 * 关闭条件：WiFi 失败路径下拿到 IP 后由 app_main 关；③/④ 属于「用户主动要配网」，
 *   不会被 WiFi 连上事件关掉，改由保持超时（APP_PROV_HOLD_SEC）回收。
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
#include <stdint.h>
#include "esp_err.h"

/*
 * 配置写入成功后的通知（由 app_main 注册）。参数是从 app_config 读回的
 * 最新 host_ip / ctrl_port —— 让控制通道立刻改用新目标，不必重启。
 * 注意：本回调运行在 NimBLE host task 上下文，不要做耗时操作。
 */
typedef void (*ble_prov_applied_cb_t)(const char *host_ip, uint16_t port);
void ble_prov_set_applied_cb(ble_prov_applied_cb_t cb);

/* 记录本次配网是被什么触发的，写进 GATT 状态文本 note= 行供现场读回 */
void ble_prov_set_reason(const char *reason);

esp_err_t ble_prov_start(void);
void      ble_prov_stop(void);
bool      ble_prov_active(void);
