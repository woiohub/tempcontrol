# heater 只依赖「状态上报 + 串口驱动 + 时钟」：
# 档位编码、帧布局、校验都在本组件内，不反向依赖 app_config（E-043）。
idf_component_register(
    SRCS "heater.c"
    INCLUDE_DIRS "include"
    REQUIRES app_state driver esp_timer
)
