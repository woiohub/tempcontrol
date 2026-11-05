# 温控节点的控制通道：只带串口相关组件。
# 摄像头/视频相关（camera_hal / video_srv）不在本工程，见 ../firmware。
idf_component_register(
    SRCS "ctrl_srv.c"
    INCLUDE_DIRS "include"
    REQUIRES proto app_config app_state heater net_conn esp_timer lwip
)
