idf_component_register(
    SRCS "app_main.c"
    INCLUDE_DIRS "."
    REQUIRES proto app_config app_state heater ctrl_srv
             wifi_mgr ble_prov nvs_flash esp_wifi esp_event esp_timer
             driver
)
