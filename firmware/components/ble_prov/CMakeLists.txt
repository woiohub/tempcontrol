idf_component_register(
    SRCS "ble_prov.c"
    INCLUDE_DIRS "include"
    REQUIRES app_config app_state wifi_mgr bt esp_hw_support proto
)
