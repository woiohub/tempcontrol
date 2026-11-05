# 灶台视觉系统 —— 温控节点 (ESP32-WROOM-32 / ESP-IDF)
#
# 本工程只负责灶台温控：串口读帧 → 上抛；上位机指令 → 原样写回串口；
# 以及本设备的 WiFi / 上位机 IP / 端口配置与蓝牙配网。
# 摄像头与视频通道在 ../firmware（ESP32-S3-CAM），两个工程各自独立、不共享源码。
cmake_minimum_required(VERSION 3.16)

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(stove_heater)
