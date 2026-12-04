/*
 * ctrl_srv —— 控制通道（端口默认 8888）
 *
 * 职责：握手、指令下发与 ACK、遥测推送、配置读写、日志/事件转发、心跳与链路超时。
 *
 * 连接方向：**设备是客户端**，启动后主动连接上位机的固定 IP；断开后指数退避重连。
 * 单连接模型（对应单台设备/单台上位机）。
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include "esp_err.h"
#include "proto.h"

/* host_ip 为空时返回 ESP_ERR_INVALID_ARG 并打印原因 */
esp_err_t ctrl_srv_start(const char *host_ip, uint16_t port);
bool      ctrl_srv_connected(void);

/* 配网写入新 host/ctrl 后热更新连接目标，无需重启（E-060 / E-063） */
void      ctrl_srv_set_target(const char *host_ip, uint16_t port);

/* 供其它模块主动推送（内部加锁，可在任务上下文调用） */
void ctrl_srv_send(uint8_t type, uint32_t seq, const tlv_w_t *payload);

/* 广播一条事件（异步，下一轮推送发出） */
void ctrl_srv_post_event(uint8_t event_code, const char *detail);
