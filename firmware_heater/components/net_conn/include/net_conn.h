/*
 * net_conn —— 带超时的 TCP 主动连接（控制/视频两个通道共用）
 *
 * 为什么需要它：设备现在是客户端，上位机可能没开机。阻塞式 connect() 在
 * ARP 解析失败时要等十几秒，重连退避会完全失效（表现为"卡住不动"）。
 * 这里用「非阻塞 connect + select 超时」把它压到固定上限。
 */
#pragma once

#include <stdint.h>

/*
 * 连接 ip:port，timeout_ms 内未建立则放弃。
 * 成功返回 fd（已恢复为**阻塞模式**，便于调用方用 SO_RCVTIMEO/SO_SNDTIMEO 控制节奏）；
 * 失败返回 -1。本函数不打印日志，由调用方按自己的频率记录。
 */
int net_conn_connect(const char *ip, uint16_t port, uint32_t timeout_ms);
