# 灶台视觉系统 —— 摄像头节点 (ESP32-S3-CAM / ESP-IDF)
#
# 本工程只负责摄像头：采集 → JPEG 编码 → 视频通道发送。
# 灶台温控（串口 / 调火 / 关火 / 设备配置）在 ../firmware_heater（ESP32）里，
# 两个工程各自独立、不共享任何源码。
cmake_minimum_required(VERSION 3.16)

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(stove_cam)
