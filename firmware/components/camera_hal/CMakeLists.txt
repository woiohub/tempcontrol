idf_component_register(
    SRCS "camera_hal.c"
    INCLUDE_DIRS "include"
    REQUIRES app_config app_state esp32-camera
)
