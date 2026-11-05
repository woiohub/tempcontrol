# 摄像头节点的控制通道：只带视频相关组件。
# 温控相关（heater / 串口 / 调火关火）不在本工程，见 ../firmware_heater。
idf_component_register(
    SRCS "ctrl_srv.c"
    INCLUDE_DIRS "include"
    REQUIRES proto app_config app_state video_srv camera_hal net_conn esp_timer lwip
)
