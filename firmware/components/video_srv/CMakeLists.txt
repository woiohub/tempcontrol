idf_component_register(
    SRCS "video_srv.c"
    INCLUDE_DIRS "include"
    REQUIRES camera_hal app_config app_state proto net_conn esp32-camera esp_timer lwip
)
